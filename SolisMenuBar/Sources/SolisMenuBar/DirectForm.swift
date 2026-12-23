import Foundation
import SolisHubKit

/// Direct mode's settings as the form edits them, until they are saved.
struct DirectForm {
    /// What was stored when the form was opened.
    let saved: MonitorConfiguration
    var draft: MonitorConfiguration {
        didSet { settle() }
    }
    /// What is typed in the form's number fields.
    var entries = FigureEntries()
    /// Whether the advanced settings are open.
    var showsAdvanced = false {
        didSet { settle() }
    }

    init(saved: MonitorConfiguration = .form()) {
        self.saved = saved
        draft = saved
        settle()
    }

    /// Whether the charge order can be used: the form greys it otherwise.
    var chargeOrderInUse: Bool {
        draft.dynamicVoltageEnabled && draft.hypervoltEnabled
    }

    private mutating func settle() {
        let tidied = tidied()
        // Only when it differs, or this would call itself for ever.
        if tidied != draft {
            draft = tidied
        }
        var usable = FigureGroup.usable(
            control: draft.dynamicVoltageEnabled, advanced: showsAdvanced,
            charger: draft.hypervoltEnabled, order: draft.chargeOrder
        )
        usable.insert(.connection)
        entries.setUsable(usable)
    }

    /// The draft with any figure that cannot be saved put back to the stored
    /// one where its field is hidden or greyed. It would otherwise block Save
    /// for a reason nobody can see or put right.
    private func tidied() -> MonitorConfiguration {
        var result = draft
        if !chargeOrderInUse {
            result.chargeOrder.putBackOutOfRange(saved: saved.chargeOrder)
        }
        if !draft.dynamicVoltageEnabled, draft.minimumVoltage >= draft.maximumVoltage {
            result.minimumVoltage = saved.minimumVoltage
            result.maximumVoltage = saved.maximumVoltage
        }
        let intervalIsShown: Bool = draft.dynamicVoltageEnabled && showsAdvanced
        if !intervalIsShown, draft.minimumWriteInterval < Self.shortestWriteInterval {
            result.minimumWriteInterval = saved.minimumWriteInterval
        }
        return result
    }

    private static let shortestWriteInterval: Double = 5

    /// What to correct before the form can be saved, or nil.
    var problem: String? {
        if let unread = entries.problem {
            return unread
        }
        // With control off none of the rest is passed to the poller.
        guard draft.dynamicVoltageEnabled else { return nil }
        guard draft.minimumVoltage < draft.maximumVoltage else {
            return "The minimum voltage must be below the maximum."
        }
        guard draft.minimumWriteInterval >= Self.shortestWriteInterval else {
            return "The minimum write interval must be at least 5 seconds."
        }
        return chargeOrderInUse ? draft.chargeOrder.problem : nil
    }

    var canBeSaved: Bool {
        !draft.host.trimmingCharacters(in: .whitespaces).isEmpty && problem == nil
    }
}
