import Foundation

/// Who gets the grid power left after the house, and how far that goes, as a
/// form edits it. The hub's settings and the menu bar's own both hold these
/// five values, and both apps show them the same way.
///
/// Each order has its own refinements. One that belongs to another order is
/// kept and ignored, so flipping the order and back restores it.
///
/// A refinement is nil when the hub does not know the setting: a form hides it
/// and nothing can turn it on, because an older hub refuses a key it has never
/// heard of.
public struct ChargeOrderSettings: Sendable, Equatable {
    /// "battery", "ev" or "balanced": the values keep their older names.
    public private(set) var evPriority: String
    /// The battery comes first for up to this much; 0 is no limit.
    public private(set) var batteryFirstKw: Double?
    /// At this level the car comes first; 100 is never.
    public private(set) var batteryFirstUntilPercent: Int?
    /// The car comes first for up to this much; 0 is no limit.
    public private(set) var evFirstKw: Double?
    /// The car's part of what the house leaves; 0 is the behaviour from before
    /// there was a share.
    public private(set) var evSharePercent: Int?

    public static let noLimitKw: Double = 0
    public static let alwaysPercent: Int = 100
    public static let noSharePercent: Int = 0

    public static let batteryFirstKwRange: ClosedRange<Double> = 0.5...25
    public static let batteryFirstUntilPercentRange: ClosedRange<Int> = 10...100
    public static let evFirstKwRange: ClosedRange<Double> = 1.5...25
    public static let evSharePercentRange: ClosedRange<Int> = 10...90

    private static let startingBatteryKw: Double = 3
    private static let startingBatteryPercent: Int = 80
    private static let startingCarKw: Double = 4
    private static let startingSharePercent: Int = 50

    /// The last figure of each refinement, for its switch to go back to.
    public private(set) var lastFigures: ChargeOrderFigures

    public init(
        evPriority: String,
        batteryFirstKw: Double? = nil,
        batteryFirstUntilPercent: Int? = nil,
        evFirstKw: Double? = nil,
        evSharePercent: Int? = nil,
        lastFigures: ChargeOrderFigures = ChargeOrderFigures()
    ) {
        self.evPriority = evPriority
        self.batteryFirstKw = batteryFirstKw
        self.batteryFirstUntilPercent = batteryFirstUntilPercent
        self.evFirstKw = evFirstKw
        self.evSharePercent = evSharePercent
        self.lastFigures = lastFigures
    }

    // MARK: Order

    /// Chooses who comes first. `saved` is what the form was loaded with.
    ///
    /// Choosing to share needs a share, so one is filled in, unless sharing is
    /// what is saved: someone who only looked at another order must find their
    /// own again, and that includes sharing with no share set. Leaving it puts
    /// back the saved share for the same reason.
    public mutating func choose(_ priority: String, saved: ChargeOrderSettings?) {
        guard priority != evPriority else { return }
        putBackOutOfRange(saved: saved)
        if priority == "balanced" {
            if let saved, saved.evPriority == "balanced" {
                evSharePercent = saved.evSharePercent
            } else if evSharePercent == Self.noSharePercent {
                evSharePercent = Self.startingSharePercent
            }
        } else if evPriority == "balanced", let saved {
            evSharePercent = saved.evSharePercent
        }
        evPriority = priority
    }

    /// Puts any figure out of its range back to the saved one. For when its
    /// field goes away or is greyed: nobody could then see or correct it, and
    /// solis-poll refuses it even where it is not used.
    public mutating func putBackOutOfRange(saved: ChargeOrderSettings?) {
        if !Self.isAllowed(batteryFirstKw, in: Self.batteryFirstKwRange, off: Self.noLimitKw) {
            batteryFirstKw = saved?.batteryFirstKw ?? Self.noLimitKw
        }
        if !Self.isAllowed(
            batteryFirstUntilPercent, in: Self.batteryFirstUntilPercentRange, off: Self.alwaysPercent
        ) {
            batteryFirstUntilPercent = saved?.batteryFirstUntilPercent ?? Self.alwaysPercent
        }
        if !Self.isAllowed(evFirstKw, in: Self.evFirstKwRange, off: Self.noLimitKw) {
            evFirstKw = saved?.evFirstKw ?? Self.noLimitKw
        }
        if !Self.isAllowed(evSharePercent, in: Self.evSharePercentRange, off: Self.noSharePercent) {
            evSharePercent = saved?.evSharePercent ?? Self.noSharePercent
        }
    }

    private static func isAllowed<Value: Comparable>(
        _ figure: Value?, in range: ClosedRange<Value>, off: Value
    ) -> Bool {
        guard let figure else { return true }
        return figure == off || range.contains(figure)
    }

    // MARK: Battery first

    public var hasBatteryLimit: Bool {
        get { (batteryFirstKw ?? Self.noLimitKw) != Self.noLimitKw }
        set {
            guard batteryFirstKw != nil, newValue != hasBatteryLimit else { return }
            if newValue {
                batteryFirstKw = lastFigures.batteryLimitKw ?? Self.startingBatteryKw
            } else {
                rememberBatteryLimit()
                batteryFirstKw = Self.noLimitKw
            }
        }
    }

    /// The figure beside the switch: with the switch off, the one that turning
    /// it on starts at. Zero is not taken from the field, because it means "no
    /// limit" and is also what someone types on the way to 0.5.
    public var batteryLimitKw: Double {
        get {
            guard hasBatteryLimit, let batteryFirstKw else {
                return lastFigures.batteryLimitKw ?? Self.startingBatteryKw
            }
            return batteryFirstKw
        }
        set {
            guard hasBatteryLimit, newValue != Self.noLimitKw else { return }
            if lastFigures.batteryLimitKw == nil { rememberBatteryLimit() }
            batteryFirstKw = newValue
        }
    }

    // A figure is remembered when its switch is turned off, and once before the
    // first edit. Not at every edit: 60 is typed as 6 first, and 100 as 10,
    // and neither of those is a figure anybody chose.

    private mutating func rememberBatteryLimit() {
        guard let batteryFirstKw, Self.batteryFirstKwRange.contains(batteryFirstKw) else { return }
        lastFigures.batteryLimitKw = batteryFirstKw
    }

    public var hasBatteryLevel: Bool {
        get { (batteryFirstUntilPercent ?? Self.alwaysPercent) != Self.alwaysPercent }
        set {
            guard batteryFirstUntilPercent != nil, newValue != hasBatteryLevel else { return }
            if newValue {
                batteryFirstUntilPercent = lastFigures.batteryLevelPercent ?? Self.startingBatteryPercent
            } else {
                rememberBatteryLevel()
                batteryFirstUntilPercent = Self.alwaysPercent
            }
        }
    }

    /// Typing 100 turns the switch off, because 100 means "always".
    public var batteryLevelPercent: Int {
        get {
            guard hasBatteryLevel, let batteryFirstUntilPercent else {
                return lastFigures.batteryLevelPercent ?? Self.startingBatteryPercent
            }
            return batteryFirstUntilPercent
        }
        set {
            guard hasBatteryLevel else { return }
            if lastFigures.batteryLevelPercent == nil { rememberBatteryLevel() }
            batteryFirstUntilPercent = newValue
        }
    }

    private mutating func rememberBatteryLevel() {
        guard let level = batteryFirstUntilPercent, Self.batteryFirstUntilPercentRange.contains(level)
        else { return }
        lastFigures.batteryLevelPercent = level
    }

    // MARK: Car first

    public var hasCarLimit: Bool {
        get { (evFirstKw ?? Self.noLimitKw) != Self.noLimitKw }
        set {
            guard evFirstKw != nil, newValue != hasCarLimit else { return }
            if newValue {
                evFirstKw = lastFigures.carLimitKw ?? Self.startingCarKw
            } else {
                rememberCarLimit()
                evFirstKw = Self.noLimitKw
            }
        }
    }

    public var carLimitKw: Double {
        get {
            guard hasCarLimit, let evFirstKw else {
                return lastFigures.carLimitKw ?? Self.startingCarKw
            }
            return evFirstKw
        }
        set {
            guard hasCarLimit, newValue != Self.noLimitKw else { return }
            if lastFigures.carLimitKw == nil { rememberCarLimit() }
            evFirstKw = newValue
        }
    }

    private mutating func rememberCarLimit() {
        guard let evFirstKw, Self.evFirstKwRange.contains(evFirstKw) else { return }
        lastFigures.carLimitKw = evFirstKw
    }

    // MARK: Shared

    /// Off is the behaviour from before there was a share, which someone going
    /// back to an older hub also needs to be able to choose again.
    public var hasShare: Bool {
        get { (evSharePercent ?? Self.noSharePercent) != Self.noSharePercent }
        set {
            guard evSharePercent != nil, newValue != hasShare else { return }
            if newValue {
                evSharePercent = lastFigures.sharePercent ?? Self.startingSharePercent
            } else {
                rememberShare()
                evSharePercent = Self.noSharePercent
            }
        }
    }

    public var sharePercent: Int {
        get {
            guard hasShare, let evSharePercent else {
                return lastFigures.sharePercent ?? Self.startingSharePercent
            }
            return evSharePercent
        }
        set {
            guard hasShare, newValue != Self.noSharePercent else { return }
            if lastFigures.sharePercent == nil { rememberShare() }
            evSharePercent = newValue
        }
    }

    private mutating func rememberShare() {
        guard let evSharePercent, Self.evSharePercentRange.contains(evSharePercent) else { return }
        lastFigures.sharePercent = evSharePercent
    }

    // MARK: Checks

    /// What is wrong with the figures, for a form to show, or nil. solis-poll
    /// checks them too, including one that belongs to another order.
    public var problem: String? {
        if hasBatteryLimit, !Self.batteryFirstKwRange.contains(batteryLimitKw) {
            return "The battery can come first for up to 0.5 to 25 kW."
        }
        if hasBatteryLevel, !Self.batteryFirstUntilPercentRange.contains(batteryLevelPercent) {
            return "The battery level must be between 10 and 100%."
        }
        if hasCarLimit, !Self.evFirstKwRange.contains(carLimitKw) {
            return "The car can come first for up to 1.5 to 25 kW."
        }
        if hasShare, !Self.evSharePercentRange.contains(sharePercent) {
            return "The car's share must be between 10 and 90%."
        }
        return nil
    }
}

/// The last figure each refinement had, so that turning its switch off and on
/// again brings back the person's own figure and not the starting one.
///
/// Never sent and never a change: any two are equal, so that settings which
/// differ only in this still count as the same settings.
public struct ChargeOrderFigures: Sendable, Equatable {
    fileprivate(set) var batteryLimitKw: Double?
    fileprivate(set) var batteryLevelPercent: Int?
    fileprivate(set) var carLimitKw: Double?
    fileprivate(set) var sharePercent: Int?

    public init() {}

    public static func == (lhs: ChargeOrderFigures, rhs: ChargeOrderFigures) -> Bool { true }
}

/// One order as a picker lists it.
public struct ChargeOrderChoice: Identifiable, Sendable, Equatable {
    /// What is saved: "battery", "ev" or "balanced".
    public let id: String
    public let label: String
}

/// The words both apps use for the order.
///
/// Not "only the first 3 kW, then the car": that reads as an amount of energy,
/// or as a cap on the battery.
///
/// Each refinement has a switch and a field, side by side. The field has words
/// of its own, or a screen reader reads out the same name twice.
public enum ChargeOrderWording {
    public static let title = "Grid power goes to"

    public static let choices: [ChargeOrderChoice] = [
        ChargeOrderChoice(id: "battery", label: "House, battery, car"),
        ChargeOrderChoice(id: "ev", label: "House, car, battery"),
        ChargeOrderChoice(id: "balanced", label: "House, then shared"),
    ]

    public static let batteryLimit = "Battery comes first for up to"
    public static let batteryLimitFigure = "Battery's limit"
    public static let batteryLimitNote =
        "Anything above that goes to the car. The battery still gets whatever the car can't use."
    public static let batteryLevel = "Until the battery reaches"
    public static let batteryLevelFigure = "Battery level"
    public static let batteryLevelNote =
        "Then the car comes first. The battery comes first again if it falls 5 points below."
    public static let carLimit = "Car comes first for up to"
    public static let carLimitFigure = "Car's limit"
    public static let carLimitNote =
        "Anything above that goes to the battery. The car still gets whatever the battery can't use."
    public static let share = "Set the car's share"
    public static let shareFigure = "Car's share"
    public static let shareNote = "Of the power left after the house."
    /// In place of `shareNote` while the switch is off.
    public static let noShareNote =
        "Off: the car and the battery each take half of each change (older behaviour)."
    public static let footnote =
        "The house always comes first. While it is charging the car keeps at least 6 A, "
        + "about 1.4 kW, even in second place."
}

extension HubControlSettings {
    /// The five charge order settings as one value, for a form to edit.
    public var chargeOrder: ChargeOrderSettings {
        get {
            ChargeOrderSettings(
                evPriority: evPriority,
                batteryFirstKw: batteryFirstKw,
                batteryFirstUntilPercent: batteryFirstUntilPercent,
                evFirstKw: evFirstKw,
                evSharePercent: evSharePercent,
                lastFigures: chargeOrderFigures
            )
        }
        set {
            evPriority = newValue.evPriority
            batteryFirstKw = newValue.batteryFirstKw
            batteryFirstUntilPercent = newValue.batteryFirstUntilPercent
            evFirstKw = newValue.evFirstKw
            evSharePercent = newValue.evSharePercent
            chargeOrderFigures = newValue.lastFigures
        }
    }

    /// Whether the form's order section can be used: a form greys it otherwise.
    public var chargeOrderInUse: Bool { dynamicVoltageEnabled && hypervoltEnabled }

    /// Puts figures that cannot be saved back to the saved ones where the
    /// fields for them are greyed. For a form to call after every change, or a
    /// figure half typed before a switch was turned off blocks Apply for a
    /// reason nobody can see or put right.
    public mutating func putBackUnusableFigures(saved: HubControlSettings?) {
        guard let saved else { return }
        if !chargeOrderInUse {
            chargeOrder.putBackOutOfRange(saved: saved.chargeOrder)
        }
        if !dynamicVoltageEnabled, minimumVoltage >= maximumVoltage {
            minimumVoltage = saved.minimumVoltage
            maximumVoltage = saved.maximumVoltage
        }
    }

    /// Whether these settings differ from `other` in nothing outside `names`,
    /// which are the names on the wire. A name this client does not know counts
    /// for nothing, so the answer errs towards a restart.
    fileprivate func differs(from other: HubControlSettings, onlyIn names: [String]) -> Bool {
        var settings = other
        for name in names {
            switch name {
            case "ev_priority": settings.evPriority = evPriority
            case "battery_first_kw": settings.batteryFirstKw = batteryFirstKw
            case "battery_first_until_percent":
                settings.batteryFirstUntilPercent = batteryFirstUntilPercent
            case "ev_first_kw": settings.evFirstKw = evFirstKw
            case "ev_share_percent": settings.evSharePercent = evSharePercent
            case "octopus_enabled": settings.octopusEnabled = octopusEnabled
            default: break
            }
        }
        return settings == self
    }
}

extension HubControlSettings {
    /// These settings, edited from `base`, as an edit of `later` instead. What
    /// the person changed stays as they have it, and the rest is as in `later`.
    ///
    /// For a form whose hub has been given other settings since it was read.
    /// All of them are sent at once, so without this a new charge order would
    /// also put back the import limit from before.
    public func movingEdit(from base: HubControlSettings, onto later: HubControlSettings) -> HubControlSettings {
        var moved = later
        moved.chargeOrderFigures = chargeOrderFigures
        func keep<Value: Equatable>(_ setting: WritableKeyPath<HubControlSettings, Value>) {
            if self[keyPath: setting] != base[keyPath: setting] {
                moved[keyPath: setting] = self[keyPath: setting]
            }
        }
        /// Nil stays nil: a hub that does not know a setting refuses it.
        func keepIfKnown<Value: Equatable>(_ setting: WritableKeyPath<HubControlSettings, Value?>) {
            if later[keyPath: setting] != nil { keep(setting) }
        }
        keep(\.dynamicVoltageEnabled)
        keep(\.dynamicImportEnabled)
        keep(\.dynamicExportEnabled)
        keep(\.minimumVoltage)
        keep(\.maximumVoltage)
        keep(\.voltageSafetyMargin)
        keep(\.voltageDeadband)
        keep(\.maximumImportKw)
        keep(\.importHeadroomKw)
        keep(\.exportHeadroomKw)
        keep(\.maximumExportKw)
        keep(\.siteExportPermissionKw)
        keep(\.increaseStepW)
        keep(\.reductionStepW)
        keep(\.nearLimitReductionW)
        keep(\.emergencyReductionW)
        keep(\.controlSettleTime)
        keep(\.controlActivationDelay)
        keep(\.controlDeactivationDelay)
        keep(\.importActivationKw)
        keep(\.exportActivationKw)
        keep(\.minimumWriteInterval)
        keep(\.hypervoltEnabled)
        keep(\.evPriority)
        keep(\.octopusEnabled)
        keepIfKnown(\.batteryFirstKw)
        keepIfKnown(\.batteryFirstUntilPercent)
        keepIfKnown(\.evFirstKw)
        keepIfKnown(\.evSharePercent)
        return moved
    }
}

/// A form's draft once its hub has been read again.
public struct HubMovedEdit: Sendable, Equatable {
    public let draft: HubControlSettings
    /// What to tell the person before they apply it, or nil when there is
    /// nothing to say: the hub's settings are the ones the form was read with,
    /// or there was no edit.
    public let notice: String?
}

/// What applying an edit asks of the person first.
public struct HubApplyPrompt: Sendable, Equatable {
    /// The words on the button that applies it.
    public let label: String
    /// What to confirm beforehand; nil when there is nothing to warn about.
    public let warning: String?
}

extension HubSettingsState {
    private static let chargeOrderNames: [String] = [
        "ev_priority", "battery_first_kw", "battery_first_until_percent", "ev_first_kw",
        "ev_share_percent",
    ]

    /// Whether the hub's running poller takes `draft` up without a restart, or
    /// nil when the hub is too old to say.
    public func appliesWithoutRestart(_ draft: HubControlSettings) -> Bool? {
        // The hub reads Octopus itself, and tells its poller only with control
        // on, so with it off this change never reaches the poller.
        if !settings.dynamicVoltageEnabled, draft.differs(from: settings, onlyIn: ["octopus_enabled"]) {
            return true
        }
        return liveSettings.map { draft.differs(from: settings, onlyIn: $0) }
    }

    /// Whether nothing being live may only mean that the hub could not tell yet.
    /// It knows what its poller takes only once that poller has sent a sample,
    /// so the answer to a save that started one says nothing is live, and would
    /// go on saying it for as long as the form stayed loaded.
    public var liveSettingsMayBeOutOfDate: Bool {
        settings.dynamicVoltageEnabled && liveSettings?.isEmpty == true
    }

    /// `draft`, a form's edit of these settings, on the ones in `later`, which
    /// the form is to show from then on. The person has not seen those, so when
    /// there is a `notice` show it and wait for another click before applying.
    public func movingEdit(_ draft: HubControlSettings, onto later: HubSettingsState) -> HubMovedEdit {
        guard later.settings != settings else { return HubMovedEdit(draft: draft, notice: nil) }
        var moved = draft.movingEdit(from: settings, onto: later.settings)
        guard draft != settings else { return HubMovedEdit(draft: moved, notice: nil) }
        if moved.evPriority != draft.evPriority {
            // The fields of the order that was on screen have gone, as when the
            // person chooses another, so a figure half typed in one goes too.
            moved.chargeOrder.putBackOutOfRange(saved: later.settings.chargeOrder)
        }
        let changed = "The hub's settings have been changed elsewhere since this form read them. "
        return HubMovedEdit(
            draft: moved,
            notice: changed
                + (moved == later.settings
                    ? "They are shown now and already include your changes, so there is nothing to apply."
                    : "They are shown now, with your changes kept. Look them over, then apply them.")
        )
    }

    /// This, with what a later answer says about the running poller and the
    /// accounts. The settings stay as they were. For an answer that comes while
    /// a save is on its way: which of the two has the newer settings is not known.
    public func takingLiveSettings(from later: HubSettingsState) -> HubSettingsState {
        HubSettingsState(
            settings: settings,
            source: source,
            exportControlValidated: exportControlValidated,
            hypervolt: later.hypervolt,
            octopus: later.octopus,
            restarted: restarted,
            liveSettings: later.liveSettings,
            message: message
        )
    }

    /// How to ask before `draft` replaces these settings. `couldNotReadAgain`
    /// is for when the hub did not answer the read just before. There is then
    /// always something to confirm, because nobody knows what is being replaced.
    public func applyPrompt(
        for draft: HubControlSettings, couldNotReadAgain: Bool = false
    ) -> HubApplyPrompt {
        let asRead = applyPrompt(asReadFor: draft)
        guard couldNotReadAgain else { return asRead }
        let unknown = " The hub did not answer just now. Anything changed elsewhere since this form read "
            + "its settings will be put back."
        let mayBeLive = liveSettingsMayBeOutOfDate && draft.differs(from: settings, onlyIn: Self.chargeOrderNames)
        if let warning = asRead.warning, !mayBeLive {
            return HubApplyPrompt(label: asRead.label, warning: warning + unknown)
        }
        return HubApplyPrompt(
            label: "Apply",
            warning: "The hub's poller may have to restart for this, which pauses voltage control "
                + "for a few seconds." + unknown
        )
    }

    private func applyPrompt(asReadFor draft: HubControlSettings) -> HubApplyPrompt {
        let restart = HubApplyPrompt(
            label: "Apply and restart the hub's poller",
            warning: "The hub's poller stops, restores the inverter's limits, then starts again with "
                + "these settings. Voltage control pauses for a few seconds while it does."
        )
        if let live = appliesWithoutRestart(draft) {
            return live ? HubApplyPrompt(label: "Apply", warning: nil) : restart
        }
        // Hubs took the order without a restart before they said so.
        guard draft.differs(from: settings, onlyIn: ["ev_priority"]) else { return restart }
        return HubApplyPrompt(
            label: "Apply",
            warning: "The hub's poller takes up a new order while it runs. An older one has to restart "
                + "for it, which pauses voltage control for a few seconds."
        )
    }

    /// What to say once the hub has answered a save with this. `previous` is
    /// what the hub had before it. Show it only while the form still matches
    /// these settings: beside another edit it would say that one is in use.
    public func saveConfirmation(replacing previous: HubControlSettings) -> String {
        if restarted == true {
            return "Saved. The hub's poller is restoring the inverter's limits and restarting with these settings."
        }
        guard settings != previous else { return "Saved. The hub was already running these settings." }
        let inUse = "Saved. In use now."
        guard !settings.dynamicVoltageEnabled else { return inUse }
        // With control off nothing runs on the rest, but the hub reads Octopus
        // either way.
        if settings.differs(from: previous, onlyIn: ["octopus_enabled"]) { return inUse }
        return settings.octopusEnabled == previous.octopusEnabled
            ? "Saved. The hub will use these settings when dynamic control is on."
            : "Saved."
    }
}
