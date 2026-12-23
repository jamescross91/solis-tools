import Foundation
import SolisHubKit
import XCTest

@testable import SolisMenuBar

final class FigureEntriesTests: XCTestCase {
    private static let british = Locale(identifier: "en_GB")
    private static let german = Locale(identifier: "de_DE")
    private let limit = FigureFieldID(group: .batteryLimit, label: "Limit", takesZero: false)
    private let power = FigureFieldID(group: .limits, label: "Power")
    private let step = FigureFieldID(group: .limits, label: "Step", isWhole: true)

    func testOnlyAWholeFigureIsRead() {
        for (text, figure) in [
            ("6", 6), (" 6 ", 6), ("6.", 6), (".5", 0.5), ("0", 0), ("3.25", 3.25), ("1,000", 1_000),
        ] as [(String, Double)] {
            XCTAssertEqual(power.read(text, locale: Self.british), figure, text)
        }
        for text in ["", " ", ".", "x", "6 kW", "6x", "1.2.3", "-6", "1e3", "nan", "inf", "0x10", "1234567890"] {
            XCTAssertNil(power.read(text, locale: Self.british), text)
        }
        XCTAssertEqual(step.read("500", locale: Self.british), 500)
        XCTAssertNil(step.read("500.5", locale: Self.british))
        XCTAssertNil(limit.read("0", locale: Self.british))
        XCTAssertNil(limit.read("0.0", locale: Self.british))
        XCTAssertEqual(limit.read("0.5", locale: Self.british), 0.5)
    }

    /// 1,5 is one and a half in some places and a slip in others. It is fifteen
    /// in none.
    func testACommaIsNeverGuessedAt() {
        XCTAssertEqual(power.read("1,5", locale: Self.german), 1.5)
        XCTAssertNil(power.read("1,5", locale: Self.british))
        XCTAssertNil(power.read("1.5", locale: Self.german))
        XCTAssertEqual(power.read("1.000", locale: Self.german), 1_000)
        XCTAssertNil(power.read("1,00", locale: Self.british))
        XCTAssertNil(power.read(",500", locale: Self.british))
    }

    func testWhatAFieldShowsCanBeReadBack() {
        for locale in [Self.british, Self.german, Locale(identifier: "ar_EG")] {
            for value in [0, 0.5, 1.75, 212, 5_000, 14.25] {
                let text = FigureFieldID.write(value, locale: locale)
                XCTAssertEqual(power.read(text, locale: locale), value, "\(locale.identifier) \(text)")
            }
        }
        XCTAssertEqual(FigureFieldID.write(5_000, locale: Self.british), "5000")
    }

    /// "1." is 1, and must not lose its point on the way to 1.5.
    func testTextIsLeftAsTypedWhileItStandsForTheSetting() {
        let point = Locale.current.decimalSeparator ?? "."
        var entries = FigureEntries(usable: [.limits])
        var value: Double = 6
        for (text, figure) in [("1", 1), ("1\(point)", 1), ("1\(point)5", 1.5)] as [(String, Double)] {
            value = entries.type(text, in: power, value: value)
            XCTAssertEqual(value, figure)
            XCTAssertEqual(entries.text(for: power, value: value), text)
        }
        // Something other than typing has changed the setting.
        XCTAssertEqual(entries.text(for: power, value: 4), "4")
    }

    func testTheSettingGoesBackWhileTheTextIsNoFigure() {
        var entries = FigureEntries(usable: [.limits])
        var value: Double = 14
        value = entries.type("1", in: power, value: value)
        XCTAssertEqual(value, 1)
        value = entries.type("", in: power, value: value)
        XCTAssertEqual(value, 14)
        XCTAssertEqual(entries.text(for: power, value: value), "")
        XCTAssertEqual(entries.problem, "Power: enter a number.")
        value = entries.type("9", in: power, value: value)
        XCTAssertEqual(value, 9)
        XCTAssertNil(entries.problem)
    }

    /// A field writes its text back as it loses the keyboard. That must neither
    /// round the setting to what is shown nor revive a field that was greyed.
    func testWritingBackWhatIsShownChangesNothing() {
        var entries = FigureEntries(usable: [.limits])
        let precise = 1.123456789
        let shown = entries.text(for: power, value: precise)
        XCTAssertEqual(entries.type(shown, in: power, value: precise), precise)

        XCTAssertEqual(entries.type("", in: power, value: 6), 6)
        entries.setUsable([])
        XCTAssertEqual(entries.type("", in: power, value: 6), 6)
        entries.setUsable([.limits])
        XCTAssertNil(entries.problem)
        XCTAssertEqual(entries.text(for: power, value: 6), "6")
    }

    func testAProblemIsFoundInItsOwnPartOfTheForm() {
        var entries = FigureEntries(usable: [.limits, .batteryLimit])
        _ = entries.type("0", in: limit, value: 3)
        _ = entries.type("5.5.5", in: step, value: 500)
        XCTAssertEqual(entries.problem(in: FigureGroup.chargeOrder), "Limit: enter a number above 0.")
        XCTAssertEqual(entries.problem(in: [.limits]), "Step: enter a whole number.")
        XCTAssertNil(entries.problem(in: [.advanced]))
    }
}

/// Direct mode's form, as it is typed in and saved.
@MainActor
final class DirectFormTests: XCTestCase {
    private func form(control: Bool = true, charger: Bool = true) throws -> DirectForm {
        var saved = MonitorConfiguration.form(try temporaryDefaults(prefix: "solis-direct-form"))
        saved.host = "192.0.2.1"
        saved.dynamicVoltageEnabled = control
        saved.hypervoltEnabled = charger
        saved.batteryFirstKw = 6
        return DirectForm(saved: saved)
    }

    private func typeLimit(_ text: String, into form: inout DirectForm) {
        form.draft.chargeOrder.batteryLimitKw = form.entries.type(
            text, in: ChargeOrderForm.batteryLimitField, value: form.draft.chargeOrder.batteryLimitKw
        )
    }

    func testWhatIsTypedIsWhatIsSaved() throws {
        var form = try form()
        XCTAssertTrue(form.canBeSaved)
        let port = FigureFieldID(group: .connection, label: "Port", isWhole: true)
        form.draft.port = Int(form.entries.type("1502", in: port, value: Double(form.draft.port)))
        typeLimit("8", into: &form)
        XCTAssertEqual(form.draft.port, 1_502)
        XCTAssertEqual(form.draft.batteryFirstKw, 8)
        XCTAssertTrue(form.canBeSaved)
        typeLimit("0", into: &form)
        XCTAssertFalse(form.canBeSaved)
        XCTAssertEqual(form.problem, "Battery's limit: enter a number above 0.")
    }

    func testAHiddenOrGreyedFigureNeverBlocksSaving() throws {
        let hides: [(String, (inout DirectForm) -> Void)] = [
            ("another order", { $0.draft.chargeOrder.choose("ev", saved: $0.saved.chargeOrder) }),
            ("limit off", { $0.draft.chargeOrder.hasBatteryLimit = false }),
            ("no charger", { $0.draft.hypervoltEnabled = false }),
            ("control off", { $0.draft.dynamicVoltageEnabled = false }),
        ]
        for text in ["", "0.1", "26"] {
            for (name, hide) in hides {
                var form = try form()
                typeLimit(text, into: &form)
                XCTAssertFalse(form.canBeSaved, "\(name), \(text)")
                hide(&form)
                XCTAssertTrue(form.canBeSaved, "\(name), \(text)")
                XCTAssertNil(form.draft.chargeOrder.problem, "\(name), \(text)")
            }
        }

        var form = try form()
        form.showsAdvanced = true
        form.draft.minimumWriteInterval = 1
        form.draft.minimumVoltage = 279
        XCTAssertEqual(form.problem, "The minimum voltage must be below the maximum.")
        form.draft.minimumVoltage = 215
        XCTAssertEqual(form.problem, "The minimum write interval must be at least 5 seconds.")
        form.showsAdvanced = false
        XCTAssertTrue(form.canBeSaved)
        XCTAssertEqual(form.draft.minimumWriteInterval, 5)
        form.draft.minimumVoltage = 279
        form.draft.dynamicVoltageEnabled = false
        XCTAssertTrue(form.canBeSaved)
        XCTAssertEqual(form.draft.minimumVoltage, 215)
        form.draft.host = " "
        XCTAssertFalse(form.canBeSaved)
    }

    /// The stored settings have to carry the figure between two clicks.
    func testALimitTurnedOffAndOnAgainKeepsItsFigure() throws {
        var form = try form()
        form.draft.chargeOrder.hasBatteryLimit = false
        XCTAssertEqual(form.draft.batteryFirstKw, 0)
        form.draft.chargeOrder.hasBatteryLimit = true
        XCTAssertEqual(form.draft, form.saved)
    }
}
