import Foundation
import SolisHubKit
import SwiftUI

/// Fields of a settings form that come, go and are greyed together.
enum FigureGroup: Hashable, CaseIterable {
    case connection, limits, advanced, batteryLimit, batteryLevel, carLimit, share

    static let chargeOrder: Set<FigureGroup> = [.batteryLimit, .batteryLevel, .carLimit, .share]

    /// The groups a person can type in now.
    static func usable(
        control: Bool, advanced: Bool, charger: Bool, order: ChargeOrderSettings
    ) -> Set<FigureGroup> {
        guard control else { return [] }
        var groups: Set<FigureGroup> = [.limits]
        if advanced {
            groups.insert(.advanced)
        }
        guard charger else { return groups }
        switch order.evPriority {
        case "battery":
            if order.hasBatteryLimit { groups.insert(.batteryLimit) }
            if order.hasBatteryLevel { groups.insert(.batteryLevel) }
        case "ev":
            if order.hasCarLimit { groups.insert(.carLimit) }
        case "balanced":
            if order.hasShare { groups.insert(.share) }
        default:
            break
        }
        return groups
    }
}

/// One number field: what it is called, and what it can hold.
struct FigureFieldID: Hashable {
    let group: FigureGroup
    let label: String
    var isWhole: Bool = false
    /// False where 0 means "off" and a switch says that instead.
    var takesZero: Bool = true

    /// The figure `text` stands for, or nil while it is not one this field takes.
    ///
    /// Strict, because every keystroke is read: nothing is guessed from
    /// half a number, and a comma counts for thousands only where thousands
    /// are, so that 1,5 is never taken for 15.
    func read(_ text: String, locale: Locale = .current) -> Double? {
        let point = locale.decimalSeparator ?? "."
        let parts = text.trimmingCharacters(in: .whitespaces).components(separatedBy: point)
        guard parts.count <= (isWhole ? 1 : 2) else { return nil }
        guard let whole = Self.digits(parts[0], grouping: locale.groupingSeparator) else { return nil }
        let fraction: String? = parts.count == 2 ? Self.digits(parts[1], grouping: nil) : ""
        guard let fraction, !(whole + fraction).isEmpty else { return nil }
        // Nine digits is more than any setting needs, and always fits an Int.
        guard whole.count <= 9, let figure = Double("0\(whole).\(fraction)0") else { return nil }
        return figure == 0 && !takesZero ? nil : figure
    }

    /// `text` in the digits 0 to 9, which may be empty, or nil if anything else
    /// is in it.
    private static func digits(_ text: String, grouping: String?) -> String? {
        var groups = [text]
        if let grouping, !grouping.isEmpty {
            groups = text.components(separatedBy: grouping)
        }
        if groups.count > 1 {
            guard (1...3).contains(groups[0].count) else { return nil }
            guard groups.dropFirst().allSatisfy({ $0.count == 3 }) else { return nil }
        }
        var result = ""
        for character in groups.joined() {
            // Also the digits of scripts that have their own.
            guard let digit = character.wholeNumberValue, (0...9).contains(digit) else { return nil }
            result += String(digit)
        }
        return result
    }

    /// Without separators for thousands, which would be in the way of editing.
    static func write(_ value: Double, locale: Locale = .current) -> String {
        value.formatted(.number.grouping(.never).locale(locale))
    }
}

/// What is typed in a form's number fields.
///
/// On a Mac, clicking a button does not take the keyboard from a text field,
/// and `TextField(value:format:)` hands its figure over only when it loses the
/// keyboard or Return is pressed. Someone who typed 6 and clicked Apply sent
/// the figure from before. So the fields hold text, each keystroke reaches the
/// setting, and text that is not a figure is a problem that blocks Apply.
struct FigureEntries {
    private struct Entry {
        let text: String
        /// Nil while the text is not a figure.
        let figure: Double?
        /// The setting from before any typing. It is put back while the text is
        /// not a figure: clearing 14 goes through 1, which nobody chose.
        let start: Double

        var value: Double { figure ?? start }
    }

    private var entries: [FigureFieldID: Entry] = [:]
    private var usable: Set<FigureGroup>

    init(usable: Set<FigureGroup> = []) {
        self.usable = usable
    }

    /// Text in a field that has gone or been greyed is dropped: nobody could
    /// correct it, and the setting behind it is a figure already.
    mutating func setUsable(_ groups: Set<FigureGroup>) {
        usable = groups
        entries = entries.filter { groups.contains($0.key.group) }
    }

    mutating func clear() {
        entries = [:]
    }

    /// Takes back what `clear` dropped, except where there is newer text.
    mutating func putBack(_ earlier: FigureEntries) {
        entries.merge(earlier.entries) { newer, _ in newer }
        setUsable(usable)
    }

    /// What `field` shows for a setting at `value`: the text as typed while it
    /// still stands for that, or the setting if something else has changed it.
    func text(for field: FigureFieldID, value: Double) -> String {
        guard let entry = entries[field], entry.value == value else {
            return FigureFieldID.write(value)
        }
        return entry.text
    }

    /// Takes what has been typed and returns what the setting should now be.
    mutating func type(_ text: String, in field: FigureFieldID, value: Double) -> Double {
        // A field also writes its text back as it loses the keyboard. That is
        // no edit, and by then the field may be greyed.
        guard usable.contains(field.group), text != self.text(for: field, value: value) else {
            return value
        }
        var start = value
        if let entry = entries[field], entry.value == value {
            start = entry.start
        }
        let entry = Entry(text: text, figure: field.read(text), start: start)
        entries[field] = entry
        return entry.value
    }

    /// What to correct before the form can be used, or nil.
    var problem: String? {
        problem(in: Set(FigureGroup.allCases))
    }

    func problem(in groups: Set<FigureGroup>) -> String? {
        let unread: [FigureFieldID] = entries.filter { $0.value.figure == nil }.map(\.key)
        let first = unread.filter { groups.contains($0.group) }.min { $0.label < $1.label }
        guard let first else { return nil }
        let number = first.isWhole ? "a whole number" : "a number"
        return first.takesZero
            ? "\(first.label): enter \(number)."
            : "\(first.label): enter \(number) above 0."
    }
}

/// A number field that changes its setting as it is typed in.
struct FigureField: View {
    let field: FigureFieldID
    @Binding var value: Double
    @Binding var entries: FigureEntries
    var width: CGFloat = 75

    init(
        _ field: FigureFieldID, value: Binding<Double>, entries: Binding<FigureEntries>,
        width: CGFloat = 75
    ) {
        self.field = field
        self.width = width
        _value = value
        _entries = entries
    }

    /// For a whole number. `field` must say it is one.
    init(
        _ field: FigureFieldID, value: Binding<Int>, entries: Binding<FigureEntries>,
        width: CGFloat = 75
    ) {
        let figure = Binding<Double>(
            get: { Double(value.wrappedValue) },
            set: { value.wrappedValue = Int($0) }
        )
        self.init(field, value: figure, entries: entries, width: width)
    }

    var body: some View {
        TextField(field.label, text: text)
            .textFieldStyle(.roundedBorder)
            .frame(width: width)
            .accessibilityLabel(field.label)
    }

    private var text: Binding<String> {
        Binding<String>(
            get: { entries.text(for: field, value: value) },
            set: { typed in
                let figure: Double = entries.type(typed, in: field, value: value)
                if figure != value {
                    value = figure
                }
            }
        )
    }
}

/// A labelled number with its unit, as both settings forms list them.
struct FigureRow: View {
    private let label: String
    private let unit: String
    private let field: FigureField

    init(
        _ label: String, _ value: Binding<Double>, unit: String, in group: FigureGroup,
        entries: Binding<FigureEntries>, width: CGFloat = 75
    ) {
        self.label = label
        self.unit = unit
        field = FigureField(
            FigureFieldID(group: group, label: label), value: value, entries: entries, width: width
        )
    }

    init(
        _ label: String, _ value: Binding<Int>, unit: String, in group: FigureGroup,
        entries: Binding<FigureEntries>, width: CGFloat = 75
    ) {
        self.label = label
        self.unit = unit
        field = FigureField(
            FigureFieldID(group: group, label: label, isWhole: true), value: value, entries: entries,
            width: width
        )
    }

    var body: some View {
        LabeledContent(label) {
            field
            if !unit.isEmpty {
                Text(unit).foregroundStyle(.secondary)
            }
        }
    }
}

/// Why a form cannot be applied or saved.
struct FormProblem: View {
    let text: String?

    var body: some View {
        if let text {
            Label(text, systemImage: "exclamationmark.triangle")
                .font(.caption)
                .foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}
