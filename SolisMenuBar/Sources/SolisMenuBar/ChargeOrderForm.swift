import SolisHubKit
import SwiftUI

/// Who gets the grid power left after the house: the same section in the hub's
/// settings and in Direct mode's.
struct ChargeOrderForm: View {
    @Binding var order: ChargeOrderSettings
    /// What is in force until the form is applied.
    let saved: ChargeOrderSettings?
    @Binding var entries: FigureEntries

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            picker
            refinements
            FormProblem(text: problem)
            ChargeOrderNote(text: ChargeOrderWording.footnote)
        }
    }

    private var problem: String? {
        entries.problem(in: FigureGroup.chargeOrder) ?? order.problem
    }

    private var picker: some View {
        let selection = Binding<String>(
            get: { order.evPriority },
            set: { order.choose($0, saved: saved) }
        )
        return Picker(ChargeOrderWording.title, selection: selection) {
            ForEach(ChargeOrderWording.choices) { choice in
                Text(choice.label).tag(choice.id)
            }
        }
    }

    /// Only the chosen order's own refinements, and only those the hub knows.
    @ViewBuilder
    private var refinements: some View {
        switch order.evPriority {
        case "battery":
            if order.batteryFirstKw != nil {
                batteryLimit
            }
            if order.batteryFirstUntilPercent != nil {
                batteryLevel
            }
        case "ev":
            if order.evFirstKw != nil {
                carLimit
            }
        case "balanced":
            if order.evSharePercent != nil {
                share
            }
        default:
            EmptyView()
        }
    }

    private var batteryLimit: some View {
        ChargeOrderRefinement(
            label: ChargeOrderWording.batteryLimit, isOn: $order.hasBatteryLimit, unit: "kW",
            note: ChargeOrderWording.batteryLimitNote
        ) {
            FigureField(
                Self.batteryLimitField, value: $order.batteryLimitKw, entries: $entries, width: 60
            )
        }
    }

    private var batteryLevel: some View {
        ChargeOrderRefinement(
            label: ChargeOrderWording.batteryLevel, isOn: $order.hasBatteryLevel, unit: "%",
            note: ChargeOrderWording.batteryLevelNote
        ) {
            FigureField(
                Self.batteryLevelField, value: $order.batteryLevelPercent, entries: $entries, width: 60
            )
        }
    }

    private var carLimit: some View {
        ChargeOrderRefinement(
            label: ChargeOrderWording.carLimit, isOn: $order.hasCarLimit, unit: "kW",
            note: ChargeOrderWording.carLimitNote
        ) {
            FigureField(Self.carLimitField, value: $order.carLimitKw, entries: $entries, width: 60)
        }
    }

    private var share: some View {
        let isOn: Bool = order.hasShare
        return ChargeOrderRefinement(
            label: ChargeOrderWording.share, isOn: $order.hasShare, unit: "%",
            note: isOn ? ChargeOrderWording.shareNote : ChargeOrderWording.noShareNote
        ) {
            FigureField(Self.shareField, value: $order.sharePercent, entries: $entries, width: 60)
        }
    }

    static let batteryLimitField = FigureFieldID(
        group: .batteryLimit, label: ChargeOrderWording.batteryLimitFigure, takesZero: false
    )
    static let batteryLevelField = FigureFieldID(
        group: .batteryLevel, label: ChargeOrderWording.batteryLevelFigure, isWhole: true
    )
    static let carLimitField = FigureFieldID(
        group: .carLimit, label: ChargeOrderWording.carLimitFigure, takesZero: false
    )
    static let shareField = FigureFieldID(
        group: .share, label: ChargeOrderWording.shareFigure, isWhole: true, takesZero: false
    )
}

/// A refinement's switch with the figure it turns on, and what that means. The
/// figure shows while the switch is off as well: it is what turning it on
/// starts at.
private struct ChargeOrderRefinement<Figure: View>: View {
    let label: String
    @Binding var isOn: Bool
    let unit: String
    let note: String
    @ViewBuilder let figure: () -> Figure

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Toggle(label, isOn: $isOn)
                figure()
                    .disabled(!isOn)
                Text(unit).foregroundStyle(.secondary)
            }
            ChargeOrderNote(text: note)
        }
    }
}

private struct ChargeOrderNote: View {
    let text: String

    var body: some View {
        Text(text)
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }
}
