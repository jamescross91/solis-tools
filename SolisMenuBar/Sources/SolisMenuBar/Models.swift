import Foundation
import SolisHubKit

struct HistoryPoint: Identifiable, Sendable {
    let id = UUID()
    let date: Date
    let meterVoltageV: Double?
    let inverterTemperatureC: Double
    let houseLoadKw: Double
    let batteryFlowKw: Double
    let gridImportPositiveKw: Double
    let pvKw: Double?
    let controlState: String?
    let controlAction: String?
    let controlReason: String?
    let controlEmergency: Bool
    let controlMode: String?
    let importLimitW: Int?
    let exportLimitW: Int?

    init(date: Date, reading: InverterReading, voltageControl: VoltageControlDetails? = nil) {
        self.date = date
        meterVoltageV = reading.meterVoltageV
        inverterTemperatureC = reading.inverterTemperatureC
        houseLoadKw = reading.houseLoadKw
        batteryFlowKw = reading.batteryFlowKw
        gridImportPositiveKw = reading.gridImportPositiveKw
        pvKw = reading.pvKw
        controlState = voltageControl?.state
        controlAction = voltageControl?.action
        controlReason = voltageControl?.reason
        controlEmergency = voltageControl?.emergency ?? false
        controlMode = voltageControl?.mode
        importLimitW = voltageControl?.importActuator.commandedW
        exportLimitW = voltageControl?.exportActuator.commandedW
    }

    /// A point rebuilt from the hub's stored history. The hub keeps only the
    /// numeric fields of each sample, so the control reason is not available.
    init?(entry: HubHistoryEntry) {
        guard let date = entry.date else { return nil }
        let control = entry.voltageControl
        self.date = date
        meterVoltageV = entry.reading.meterVoltageV
        inverterTemperatureC = entry.reading.inverterTemperatureC
        houseLoadKw = entry.reading.houseLoadKw
        batteryFlowKw = entry.reading.batteryFlowKw
        gridImportPositiveKw = entry.reading.gridImportPositiveKw
        pvKw = entry.reading.pvKw
        controlState = control?.state
        controlAction = control?.action
        controlReason = nil
        controlEmergency = control?.emergency ?? false
        controlMode = control?.mode
        importLimitW = control?.importActuator?.commandedW
        exportLimitW = control?.exportActuator?.commandedW
    }
}

private struct TimeSeriesStorage<Element: Sendable>: Sendable {
    private var storage: [Element] = []
    private var startIndex = 0

    var elements: [Element] {
        guard startIndex < storage.count else { return [] }
        return Array(storage[startIndex...])
    }

    var last: Element? {
        startIndex < storage.count ? storage.last : nil
    }

    mutating func append(_ element: Element) {
        storage.append(element)
    }

    mutating func replaceLast(with element: Element) {
        guard startIndex < storage.count else { return }
        storage[storage.count - 1] = element
    }

    mutating func discardPrefix(while shouldDiscard: (Element) -> Bool) {
        while startIndex < storage.count, shouldDiscard(storage[startIndex]) {
            startIndex += 1
        }
        // Array.removeFirst shifts every retained element. Compact only
        // occasionally so steady-state history insertion remains amortised O(1).
        if startIndex >= 1_024, startIndex * 2 >= storage.count {
            storage.removeFirst(startIndex)
            startIndex = 0
        }
    }

    mutating func removeAll() {
        storage.removeAll(keepingCapacity: true)
        startIndex = 0
    }
}

struct ControlHistoryBuffer: Sendable {
    static let retentionInterval: TimeInterval = 30 * 60
    private var storage = TimeSeriesStorage<HistoryPoint>()

    var points: [HistoryPoint] { storage.elements }

    mutating func append(_ point: HistoryPoint) {
        storage.append(point)
        let cutoff = point.date.addingTimeInterval(-Self.retentionInterval)
        storage.discardPrefix { $0.date < cutoff }
    }

    mutating func removeAll() {
        storage.removeAll()
    }

    /// Fold in older points fetched from the hub after live samples have
    /// already arrived, dropping any that share a timestamp.
    mutating func merge(backfill: [HistoryPoint]) {
        let live = points
        removeAll()
        for point in Self.ordered(backfill + live) {
            append(point)
        }
    }

    fileprivate static func ordered(_ points: [HistoryPoint]) -> [HistoryPoint] {
        var result: [HistoryPoint] = []
        for point in points.sorted(by: { $0.date < $1.date }) where point.date != result.last?.date {
            result.append(point)
        }
        return result
    }
}

struct HistoryBuffer: Sendable {
    static let displaySampleInterval: TimeInterval = 30
    static let retentionInterval: TimeInterval = 24 * 60 * 60

    private var storage = TimeSeriesStorage<HistoryPoint>()

    var points: [HistoryPoint] { storage.elements }

    @discardableResult
    mutating func append(_ point: HistoryPoint) -> Bool {
        if let last = storage.last,
           point.date.timeIntervalSince(last.date) < Self.displaySampleInterval {
            // An emergency can be a single sample. It takes the place of the
            // ordinary one already kept, or the long charts never show it.
            guard point.controlEmergency, !last.controlEmergency else { return false }
            storage.replaceLast(with: point)
            return true
        }

        storage.append(point)
        let cutoff = point.date.addingTimeInterval(-Self.retentionInterval)
        storage.discardPrefix { $0.date < cutoff }
        return true
    }

    mutating func removeAll() {
        storage.removeAll()
    }

    /// As ControlHistoryBuffer.merge: hub history first, then whatever live
    /// samples had already been kept, in time order.
    mutating func merge(backfill: [HistoryPoint]) {
        let live = points
        removeAll()
        for point in ControlHistoryBuffer.ordered(backfill + live) {
            append(point)
        }
    }
}

struct MonitorConfiguration: Equatable, Sendable {
    var host: String
    var port: Int
    var slave: Int
    var interval: Double
    var slowInterval: Double
    var idleInterval: Double
    var inverterMaxKw: Double
    var gridMaxKw: Double
    var pvEnabled: Bool
    var dynamicVoltageEnabled: Bool
    var dynamicImportEnabled: Bool
    var dynamicExportEnabled: Bool
    var minimumVoltage: Double
    var maximumVoltage: Double
    var voltageSafetyMargin: Double
    var voltageDeadband: Double
    var maximumImportKw: Double
    var importHeadroomKw: Double
    var exportHeadroomKw: Double
    var maximumExportKw: Double
    var siteExportPermissionKw: Double
    var increaseStepW: Int
    var reductionStepW: Int
    var nearLimitReductionW: Int
    var emergencyReductionW: Int
    var controlSettleTime: Double
    var controlActivationDelay: Double
    var controlDeactivationDelay: Double
    var importActivationKw: Double
    var exportActivationKw: Double
    var minimumWriteInterval: Double
    var hypervoltEnabled: Bool
    var evPriority: String
    var batteryFirstKw: Double = ChargeOrderSettings.noLimitKw
    var batteryFirstUntilPercent: Int = ChargeOrderSettings.alwaysPercent
    var evFirstKw: Double = ChargeOrderSettings.noLimitKw
    var evSharePercent: Int = ChargeOrderSettings.noSharePercent
    /// What each charge order switch goes back to: the form's memory, not stored.
    var chargeOrderFigures = ChargeOrderFigures()
    /// Empty means the poller's own default, <state dir>/hypervolt.json,
    /// written once by hypervolt-login.
    var hypervoltCredentialsPath: String
    var octopusEnabled: Bool
    /// Empty means the poller's own default, <state dir>/octopus.json,
    /// written once by octopus-login.
    var octopusCredentialsPath: String

    static var defaultOctopusCredentialsPath: String {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("SolisTools", isDirectory: true)
            .appendingPathComponent("octopus.json")
            .path
    }

    /// Where hypervolt-login writes credentials when the user has not
    /// overridden the path, matching solis_poll.py's own default exactly so
    /// a poller launched without --hypervolt-credentials finds them.
    static var defaultHypervoltCredentialsPath: String {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("SolisTools", isDirectory: true)
            .appendingPathComponent("hypervolt.json")
            .path
    }

    /// The stored settings, or nil if no host is set yet.
    static func stored(_ defaults: UserDefaults = .standard) -> MonitorConfiguration? {
        let configuration = form(defaults)
        return configuration.host.isEmpty ? nil : configuration
    }

    /// What the settings form starts from: the stored settings, with the
    /// default for each one never saved. Nothing the form then changes counts
    /// until `save`.
    static func form(_ defaults: UserDefaults = .standard) -> MonitorConfiguration {
        let host = (defaults.string(forKey: "host") ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let interval = max(0.5, defaults.object(forKey: "pollInterval") as? Double ?? 2)
        // Worked out here, not in the call below, which is already as much as the
        // type checker should be given at once.
        let batteryFirstKw: Double = clamped(
            defaults.object(forKey: "batteryFirstKw") as? Double,
            to: ChargeOrderSettings.batteryFirstKwRange, unset: ChargeOrderSettings.noLimitKw
        )
        let batteryFirstUntilPercent: Int = clamped(
            defaults.object(forKey: "batteryFirstUntilPercent") as? Int,
            to: ChargeOrderSettings.batteryFirstUntilPercentRange,
            unset: ChargeOrderSettings.alwaysPercent
        )
        let evFirstKw: Double = clamped(
            defaults.object(forKey: "evFirstKw") as? Double,
            to: ChargeOrderSettings.evFirstKwRange, unset: ChargeOrderSettings.noLimitKw
        )
        let evSharePercent: Int = clamped(
            defaults.object(forKey: "evSharePercent") as? Int,
            to: ChargeOrderSettings.evSharePercentRange, unset: ChargeOrderSettings.noSharePercent
        )
        return MonitorConfiguration(
            host: host,
            port: defaults.object(forKey: "port") as? Int ?? 502,
            slave: defaults.object(forKey: "slave") as? Int ?? 1,
            interval: interval,
            slowInterval: max(1, defaults.object(forKey: "slowInterval") as? Double ?? 10),
            // The poller rejects an idle interval shorter than the fast one.
            idleInterval: max(interval, defaults.object(forKey: "idlePollInterval") as? Double ?? 5),
            inverterMaxKw: max(0.1, defaults.object(forKey: "inverterMaxKw") as? Double ?? 10),
            gridMaxKw: max(0.1, defaults.object(forKey: "gridMaxKw") as? Double ?? 23),
            pvEnabled: defaults.bool(forKey: "pvEnabled"),
            dynamicVoltageEnabled: defaults.bool(forKey: "dynamicVoltageEnabled"),
            dynamicImportEnabled: defaults.object(forKey: "dynamicImportEnabled") as? Bool ?? true,
            dynamicExportEnabled: defaults.bool(forKey: "dynamicExportEnabled"),
            minimumVoltage: min(279, max(180, defaults.object(forKey: "minimumVoltage") as? Double ?? 215)),
            maximumVoltage: min(280, max(181, defaults.object(forKey: "maximumVoltage") as? Double ?? 258)),
            voltageSafetyMargin: max(0.1, defaults.object(forKey: "voltageSafetyMargin") as? Double ?? 1.5),
            voltageDeadband: max(0.1, defaults.object(forKey: "voltageDeadband") as? Double ?? 0.75),
            maximumImportKw: max(1, defaults.object(forKey: "maximumImportKw") as? Double ?? 14),
            importHeadroomKw: max(
                0, defaults.object(forKey: "importHeadroomKw") as? Double ?? 2
            ),
            exportHeadroomKw: max(
                0, defaults.object(forKey: "exportHeadroomKw") as? Double ?? 1
            ),
            maximumExportKw: max(0, defaults.object(forKey: "maximumExportKw") as? Double ?? 10),
            siteExportPermissionKw: max(0, defaults.object(forKey: "siteExportPermissionKw") as? Double ?? 10),
            increaseStepW: max(100, defaults.object(forKey: "increaseStepW") as? Int ?? 200),
            reductionStepW: max(100, defaults.object(forKey: "reductionStepW") as? Int ?? 500),
            nearLimitReductionW: max(100, defaults.object(forKey: "nearLimitReductionW") as? Int ?? 1_000),
            emergencyReductionW: max(100, defaults.object(forKey: "emergencyReductionW") as? Int ?? 2_000),
            controlSettleTime: max(0, defaults.object(forKey: "controlSettleTime") as? Double ?? 5),
            controlActivationDelay: max(0, defaults.object(forKey: "controlActivationDelay") as? Double ?? 5),
            controlDeactivationDelay: max(0, defaults.object(forKey: "controlDeactivationDelay") as? Double ?? 10),
            importActivationKw: max(0, defaults.object(forKey: "importActivationKw") as? Double ?? 1),
            exportActivationKw: max(0, defaults.object(forKey: "exportActivationKw") as? Double ?? 0.5),
            minimumWriteInterval: max(5, defaults.object(forKey: "minimumWriteInterval") as? Double ?? 5),
            hypervoltEnabled: defaults.bool(forKey: "hypervoltEnabled"),
            evPriority: defaults.string(forKey: "evPriority") ?? "battery",
            batteryFirstKw: batteryFirstKw,
            batteryFirstUntilPercent: batteryFirstUntilPercent,
            evFirstKw: evFirstKw,
            evSharePercent: evSharePercent,
            hypervoltCredentialsPath: defaults.string(forKey: "hypervoltCredentialsPath") ?? "",
            octopusEnabled: defaults.bool(forKey: "octopusEnabled"),
            octopusCredentialsPath: defaults.string(forKey: "octopusCredentialsPath") ?? ""
        )
    }

    /// `unset` is outside some of the ranges, so it is never clamped into one.
    private static func clamped<Value: Comparable>(
        _ stored: Value?, to range: ClosedRange<Value>, unset: Value
    ) -> Value {
        guard let stored, stored != unset else { return unset }
        return min(range.upperBound, max(range.lowerBound, stored))
    }

    /// The five charge order settings as one value, for the form to edit.
    var chargeOrder: ChargeOrderSettings {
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
            batteryFirstKw = newValue.batteryFirstKw ?? batteryFirstKw
            batteryFirstUntilPercent = newValue.batteryFirstUntilPercent ?? batteryFirstUntilPercent
            evFirstKw = newValue.evFirstKw ?? evFirstKw
            evSharePercent = newValue.evSharePercent ?? evSharePercent
            chargeOrderFigures = newValue.lastFigures
        }
    }

    /// Stores what the form holds, under the keys `form` reads.
    func save(_ defaults: UserDefaults = .standard) {
        defaults.set(host.trimmingCharacters(in: .whitespacesAndNewlines), forKey: "host")
        defaults.set(port, forKey: "port")
        defaults.set(slave, forKey: "slave")
        defaults.set(interval, forKey: "pollInterval")
        defaults.set(slowInterval, forKey: "slowInterval")
        defaults.set(idleInterval, forKey: "idlePollInterval")
        defaults.set(inverterMaxKw, forKey: "inverterMaxKw")
        defaults.set(gridMaxKw, forKey: "gridMaxKw")
        defaults.set(pvEnabled, forKey: "pvEnabled")
        defaults.set(dynamicVoltageEnabled, forKey: "dynamicVoltageEnabled")
        defaults.set(dynamicImportEnabled, forKey: "dynamicImportEnabled")
        defaults.set(dynamicExportEnabled, forKey: "dynamicExportEnabled")
        defaults.set(minimumVoltage, forKey: "minimumVoltage")
        defaults.set(maximumVoltage, forKey: "maximumVoltage")
        defaults.set(voltageSafetyMargin, forKey: "voltageSafetyMargin")
        defaults.set(voltageDeadband, forKey: "voltageDeadband")
        defaults.set(maximumImportKw, forKey: "maximumImportKw")
        defaults.set(importHeadroomKw, forKey: "importHeadroomKw")
        defaults.set(exportHeadroomKw, forKey: "exportHeadroomKw")
        defaults.set(maximumExportKw, forKey: "maximumExportKw")
        defaults.set(siteExportPermissionKw, forKey: "siteExportPermissionKw")
        defaults.set(increaseStepW, forKey: "increaseStepW")
        defaults.set(reductionStepW, forKey: "reductionStepW")
        defaults.set(nearLimitReductionW, forKey: "nearLimitReductionW")
        defaults.set(emergencyReductionW, forKey: "emergencyReductionW")
        defaults.set(controlSettleTime, forKey: "controlSettleTime")
        defaults.set(controlActivationDelay, forKey: "controlActivationDelay")
        defaults.set(controlDeactivationDelay, forKey: "controlDeactivationDelay")
        defaults.set(importActivationKw, forKey: "importActivationKw")
        defaults.set(exportActivationKw, forKey: "exportActivationKw")
        defaults.set(minimumWriteInterval, forKey: "minimumWriteInterval")
        defaults.set(hypervoltEnabled, forKey: "hypervoltEnabled")
        defaults.set(evPriority, forKey: "evPriority")
        defaults.set(batteryFirstKw, forKey: "batteryFirstKw")
        defaults.set(batteryFirstUntilPercent, forKey: "batteryFirstUntilPercent")
        defaults.set(evFirstKw, forKey: "evFirstKw")
        defaults.set(evSharePercent, forKey: "evSharePercent")
        defaults.set(hypervoltCredentialsPath, forKey: "hypervoltCredentialsPath")
        defaults.set(octopusEnabled, forKey: "octopusEnabled")
        defaults.set(octopusCredentialsPath, forKey: "octopusCredentialsPath")
    }
}

/// When the export regulation switch may be moved. Off is always allowed: a
/// change of address leaves the switch on with no validation record, and the
/// poller then refuses to start until it is off. On needs the record.
enum ExportRegulation {
    static func maySwitch(isOn: Bool, dynamicControl: Bool, validated: Bool) -> Bool {
        isOn || (dynamicControl && validated)
    }
}

enum HistoryMetric: String, CaseIterable, Identifiable {
    case house = "House"
    case battery = "Battery"
    case grid = "Grid"
    case voltage = "Voltage"
    case temperature = "Temperature"
    case pv = "PV"

    var id: Self { self }

    var unit: String {
        switch self {
        case .voltage: "V"
        case .temperature: "°C"
        default: "kW"
        }
    }

    func value(from reading: InverterReading) -> Double? {
        switch self {
        case .house: reading.houseLoadKw
        case .battery: reading.batteryFlowKw
        // Imports positive, matching the Grid card rather than the poller's
        // export-positive convention.
        case .grid: reading.gridImportPositiveKw
        case .voltage: reading.gridVoltageV
        case .temperature: reading.inverterTemperatureC
        case .pv: reading.pvKw
        }
    }

    func value(from point: HistoryPoint) -> Double? {
        switch self {
        case .house: point.houseLoadKw
        case .battery: point.batteryFlowKw
        case .grid: point.gridImportPositiveKw
        case .voltage: point.meterVoltageV
        case .temperature: point.inverterTemperatureC
        case .pv: point.pvKw
        }
    }
}
