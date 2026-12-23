import XCTest

@testable import SolisMenuBar
import SolisHubKit

/// The stream contract tests moved to SolisHubKit with the models. What stays
/// here is the menu bar's own state: stored settings and the chart buffers.
final class StoredConfigurationTests: XCTestCase {
    private func defaults(_ values: [String: Any]) throws -> UserDefaults {
        let suite = try temporaryDefaults(prefix: "solis-tests")
        for (key, value) in values {
            suite.set(value, forKey: key)
        }
        return suite
    }

    func testNoHostMeansNothingToStart() throws {
        XCTAssertNil(MonitorConfiguration.stored(try defaults([:])))
        XCTAssertNil(MonitorConfiguration.stored(try defaults(["host": "   "])))
    }

    func testStoredSettingsAreReadWithTheDashboardDefaults() throws {
        let configuration = try XCTUnwrap(
            MonitorConfiguration.stored(try defaults(["host": " 192.168.1.57 "]))
        )
        XCTAssertEqual(configuration.host, "192.168.1.57")
        XCTAssertEqual(configuration.port, 502)
        XCTAssertEqual(configuration.slave, 1)
        XCTAssertEqual(configuration.interval, 2)
        XCTAssertEqual(configuration.slowInterval, 10)
        XCTAssertEqual(configuration.idleInterval, 5)
        XCTAssertEqual(configuration.inverterMaxKw, 10)
        XCTAssertEqual(configuration.gridMaxKw, 23)
        XCTAssertFalse(configuration.pvEnabled)
        XCTAssertFalse(configuration.dynamicVoltageEnabled)
        XCTAssertTrue(configuration.dynamicImportEnabled)
        XCTAssertFalse(configuration.dynamicExportEnabled)
        XCTAssertEqual(configuration.minimumVoltage, 215)
        XCTAssertEqual(configuration.maximumVoltage, 258)
        XCTAssertEqual(configuration.importHeadroomKw, 2)
        XCTAssertEqual(configuration.exportHeadroomKw, 1)
        XCTAssertEqual(configuration.minimumWriteInterval, 5)
        XCTAssertFalse(configuration.hypervoltEnabled)
        XCTAssertEqual(configuration.evPriority, "battery")
        XCTAssertEqual(configuration.batteryFirstKw, 0)
        XCTAssertEqual(configuration.batteryFirstUntilPercent, 100)
        XCTAssertEqual(configuration.evFirstKw, 0)
        XCTAssertEqual(configuration.evSharePercent, 0)
        XCTAssertEqual(configuration.hypervoltCredentialsPath, "")
        XCTAssertFalse(configuration.octopusEnabled)
        XCTAssertEqual(configuration.octopusCredentialsPath, "")
    }

    /// A too-short interval would make the poller hammer the inverter.
    func testUnreasonableStoredValuesAreClamped() throws {
        let configuration = try XCTUnwrap(
            MonitorConfiguration.stored(
                try defaults([
                    "host": "inverter.local",
                    "pollInterval": 0.01,
                    "idlePollInterval": 0.1,
                    "slowInterval": 0.0,
                    "inverterMaxKw": 0.0,
                    "gridMaxKw": -5.0,
                    "importHeadroomKw": -1.0,
                    "exportHeadroomKw": -2.0,
                    "pvEnabled": true,
                ])
            )
        )
        XCTAssertEqual(configuration.host, "inverter.local")
        XCTAssertEqual(configuration.interval, 0.5)
        // The idle interval can never undercut the fast one.
        XCTAssertEqual(configuration.idleInterval, 0.5)
        XCTAssertEqual(configuration.slowInterval, 1)
        XCTAssertEqual(configuration.inverterMaxKw, 0.1)
        XCTAssertEqual(configuration.gridMaxKw, 0.1)
        XCTAssertEqual(configuration.importHeadroomKw, 0)
        XCTAssertEqual(configuration.exportHeadroomKw, 0)
        XCTAssertTrue(configuration.pvEnabled)
    }

    /// The poller refuses to start with a limit out of range. Zero is in no
    /// range, but means "off" and must stay off.
    func testStoredChargeOrderFiguresAreClampedAndOffStaysOff() throws {
        let clamped = MonitorConfiguration.form(
            try defaults([
                "batteryFirstKw": 0.1, "batteryFirstUntilPercent": 5, "evFirstKw": 40.0,
                "evSharePercent": 95,
            ])
        )
        XCTAssertEqual(clamped.batteryFirstKw, 0.5)
        XCTAssertEqual(clamped.batteryFirstUntilPercent, 10)
        XCTAssertEqual(clamped.evFirstKw, 25)
        XCTAssertEqual(clamped.evSharePercent, 90)
        let off = MonitorConfiguration.form(
            try defaults(["batteryFirstKw": 0.0, "evFirstKw": 0.0, "evSharePercent": 0])
        )
        XCTAssertEqual(off.batteryFirstKw, 0)
        XCTAssertEqual(off.evFirstKw, 0)
        XCTAssertEqual(off.evSharePercent, 0)
    }

    /// The form used to write every edit straight to the preferences, so one
    /// that was never saved, dynamic control included, took effect at the next
    /// launch.
    func testAnEditCountsOnlyOnceItIsSaved() throws {
        let suite = try defaults(["host": "192.168.1.57"])
        let before = try XCTUnwrap(MonitorConfiguration.stored(suite))
        var draft = MonitorConfiguration.form(suite)
        XCTAssertEqual(draft, before)
        draft.host = " 192.168.1.58 "
        draft.dynamicVoltageEnabled = true
        XCTAssertEqual(MonitorConfiguration.stored(suite), before)

        draft.save(suite)
        let after = try XCTUnwrap(MonitorConfiguration.stored(suite))
        XCTAssertEqual(after.host, "192.168.1.58")
        XCTAssertTrue(after.dynamicVoltageEnabled)
    }

    /// Every field, each with a value that is neither its default nor
    /// another's, so that a key left out or crossed with another shows.
    func testEverySettingIsReadBackAsItWasSaved() throws {
        let saved = MonitorConfiguration(
            host: "logger.local", port: 503, slave: 2, interval: 3, slowInterval: 11,
            idleInterval: 6, inverterMaxKw: 12, gridMaxKw: 24, pvEnabled: true,
            dynamicVoltageEnabled: true, dynamicImportEnabled: false, dynamicExportEnabled: true,
            minimumVoltage: 211, maximumVoltage: 251, voltageSafetyMargin: 1.6,
            voltageDeadband: 0.8, maximumImportKw: 15, importHeadroomKw: 2.5,
            exportHeadroomKw: 1.5, maximumExportKw: 9, siteExportPermissionKw: 8,
            increaseStepW: 210, reductionStepW: 510, nearLimitReductionW: 1_010,
            emergencyReductionW: 2_010, controlSettleTime: 5.5, controlActivationDelay: 6.5,
            controlDeactivationDelay: 10.5, importActivationKw: 1.2, exportActivationKw: 0.6,
            minimumWriteInterval: 7, hypervoltEnabled: true, evPriority: "ev",
            batteryFirstKw: 3.5, batteryFirstUntilPercent: 85, evFirstKw: 4.5, evSharePercent: 40,
            hypervoltCredentialsPath: "/h.json", octopusEnabled: true,
            octopusCredentialsPath: "/o.json"
        )
        let suite = try defaults([:])
        XCTAssertEqual(MonitorConfiguration.form(suite).host, "")
        saved.save(suite)
        XCTAssertEqual(MonitorConfiguration.stored(suite), saved)
    }

    /// Off was refused once the logger's address changed, while the poller
    /// refuses to start with it on and no validation record.
    func testExportRegulationCanAlwaysBeSwitchedOffAndNeverOnWithoutARecord() {
        for dynamicControl in [true, false] {
            for validated in [true, false] {
                XCTAssertTrue(
                    ExportRegulation.maySwitch(
                        isOn: true, dynamicControl: dynamicControl, validated: validated
                    )
                )
                XCTAssertEqual(
                    ExportRegulation.maySwitch(
                        isOn: false, dynamicControl: dynamicControl, validated: validated
                    ),
                    dynamicControl && validated
                )
            }
        }
    }
}

@MainActor
final class ChargeOrderLabelTests: XCTestCase {
    func testTheDashboardSaysWhoIsFirstNowAndKeepsTheOlderWordsWithoutIt() throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let order = try decoder.decode(
            ChargeOrderDetails.self,
            from: Data(
                #"{"ev_priority": "battery", "battery_first_until_percent": 80, "first": "ev"}"#.utf8
            )
        )
        XCTAssertEqual(
            DashboardView.chargeOrderLabel(order, priority: "battery"),
            "car first, battery reached 80%"
        )
        XCTAssertEqual(
            DashboardView.chargeOrderLabel(nil, priority: "battery"), "protecting battery charging"
        )
    }
}

final class HistoryBufferTests: XCTestCase {
    func testChartSamplingCapsMarksAndPreservesTheTimeBounds() {
        let values = Array(0..<1_000)
        let sampled = chartSamples(values, maximumCount: 360)
        XCTAssertEqual(sampled.count, 360)
        XCTAssertEqual(sampled.first, 0)
        XCTAssertEqual(sampled.last, 999)
    }

    /// A control sample as the hub's history gives it.
    private func controlPoint(
        _ offset: TimeInterval, voltage: Double = 240, emergency: Bool = false
    ) throws -> HistoryPoint {
        let formatter = ISO8601DateFormatter()
        let timestamp = formatter.string(from: Date(timeIntervalSince1970: 1_000 + offset))
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let entry = try decoder.decode(
            HubHistoryEntry.self,
            from: Data(
                """
                {
                  "timestamp": "\(timestamp)",
                  "reading": {
                    "meter_voltage_v": \(voltage), "inverter_temperature_c": 30.0,
                    "house_load_kw": 1.0, "battery_flow_kw": 0.0, "grid_kw": -1.0
                  },
                  "voltage_control": {
                    "state": "Import regulating", "action": "Holding", "emergency": \(emergency)
                  }
                }
                """.utf8
            )
        )
        return try XCTUnwrap(HistoryPoint(entry: entry))
    }

    /// One emergency in a day of samples. Every eighth sample was drawn, so
    /// this one was usually not among them.
    func testTheControlChartDrawsEveryEmergencyAndExcursion() throws {
        var points = try (0..<2_880).map { try controlPoint(TimeInterval($0) * 30) }
        points[1_501] = try controlPoint(1_501 * 30, voltage: 262, emergency: true)
        points[700] = try controlPoint(700 * 30, voltage: 210)
        // The emergency need not be where the voltage was highest.
        points[2_001] = try controlPoint(2_001 * 30, voltage: 241, emergency: true)
        points[2_002] = try controlPoint(2_002 * 30, voltage: 242)
        points[2_003] = try controlPoint(2_003 * 30, voltage: 239)

        let drawn = controlChartSamples(points, maximumCount: 360)
        XCTAssertLessThanOrEqual(drawn.count, 360 + 2)
        XCTAssertEqual(drawn.first?.date, points.first?.date)
        XCTAssertEqual(drawn.last?.date, points.last?.date)
        XCTAssertEqual(drawn.map(\.date), drawn.map(\.date).sorted())
        XCTAssertEqual(drawn.filter(\.controlEmergency).count, 2)
        XCTAssertEqual(drawn.compactMap(\.meterVoltageV).max(), 262)
        XCTAssertEqual(drawn.compactMap(\.meterVoltageV).min(), 210)
        // A short series is drawn whole.
        XCTAssertEqual(controlChartSamples(Array(points.prefix(360)), maximumCount: 360).count, 360)
    }

    func testAnEmergencyBetweenTwoKeptSamplesTakesThePlaceOfTheFirst() throws {
        var buffer = HistoryBuffer()
        buffer.append(try controlPoint(0))
        XCTAssertTrue(buffer.append(try controlPoint(10, voltage: 262, emergency: true)))
        // One for each interval, as for any other sample.
        XCTAssertFalse(buffer.append(try controlPoint(20, voltage: 263, emergency: true)))
        XCTAssertFalse(buffer.append(try controlPoint(35)))
        XCTAssertTrue(buffer.append(try controlPoint(40)))
        XCTAssertEqual(buffer.points.map(\.controlEmergency), [true, false])
        XCTAssertEqual(buffer.points.first?.meterVoltageV, 262)
    }

    // MARK: What to ask the hub for

    func testAReconnectAsksOnlyForWhatWasMissed() {
        let start = Date(timeIntervalSince1970: 1_000_000)
        let window: TimeInterval = 24 * 60 * 60
        var progress = BackfillProgress(window: window)
        XCTAssertEqual(progress.begin(now: start), start.addingTimeInterval(-window))
        progress.filled(upTo: start)
        progress.received(start.addingTimeInterval(600))
        progress.interrupted()
        // Two minutes again, for a hub row that was not yet complete.
        let next = progress.begin(now: start.addingTimeInterval(660))
        XCTAssertEqual(next, start.addingTimeInterval(480))
        // Never further back than the chart goes.
        let later = start.addingTimeInterval(3 * window)
        XCTAssertEqual(progress.begin(now: later), later.addingTimeInterval(-window))

        // Samples lost in the middle of a connection end what is held there.
        progress.filled(upTo: later)
        progress.interrupted()
        progress.received(later.addingTimeInterval(600))
        XCTAssertEqual(progress.completeUpTo, later)
    }

    /// A live sample that arrives when the history did not must not hide the
    /// gap before it from the next connection.
    func testAFailedBackfillLeavesTheGapToBeAskedForAgain() {
        let start = Date(timeIntervalSince1970: 1_000_000)
        var progress = BackfillProgress(window: 24 * 60 * 60)
        _ = progress.begin(now: start)
        progress.filled(upTo: start)
        progress.interrupted()

        _ = progress.begin(now: start.addingTimeInterval(3_600))
        progress.received(start.addingTimeInterval(3_605))
        progress.interrupted()
        XCTAssertEqual(
            progress.begin(now: start.addingTimeInterval(3_700)), start.addingTimeInterval(-120)
        )
        // An empty answer proves nothing, and another hub starts from nothing.
        progress.filled(upTo: nil)
        progress.received(start.addingTimeInterval(3_705))
        XCTAssertEqual(progress.completeUpTo, start)
        progress.reset()
        XCTAssertNil(progress.completeUpTo)
    }

    private func reading() throws -> InverterReading {
        try StreamDecoder.decode(
            Data(
                """
                {
                  "schema_version": 2,
                  "timestamp": "2026-08-19T16:30:00.123+01:00",
                  "device": {
                    "model_code": 20, "dsp_version": 1, "hmi_version": 1,
                    "protocol_version": 1, "type_definition": null,
                    "profile_validated": false
                  },
                  "reading": {
                    "grid_voltage_v": 250.0, "inverter_temperature_c": 30.0,
                    "inverter_status_code": 3, "inverter_status": "Generating",
                    "battery_soc_percent": 93, "house_load_kw": 1.58,
                    "battery_kw": 1.72, "battery_flow_kw": 1.72,
                    "battery_status": "Discharging", "grid_kw": -0.5,
                    "grid_status": "Importing", "pv_kw": null,
                    "pv_today_kwh": null, "alarms": []
                  },
                  "health": {
                    "last_sample_age_s": 0.0, "latency_ms": 1.0,
                    "successful_polls": 1, "total_failures": 0,
                    "consecutive_failures": 0, "reconnects": 0
                  },
                  "error": null
                }
                """.utf8
            )
        ).reading
    }

    func testHistoryMetricsReadTheirOwnFields() throws {
        let sample = try reading()
        XCTAssertEqual(HistoryMetric.battery.value(from: sample), 1.72)
        XCTAssertEqual(HistoryMetric.house.value(from: sample), 1.58)
        XCTAssertEqual(HistoryMetric.voltage.value(from: sample), 250.0)
        XCTAssertNil(HistoryMetric.pv.value(from: sample))
    }

    /// The Grid card and the Grid chart plotted the same value with opposite
    /// signs, because the chart used the poller's export-positive convention.
    func testGridChartAndGridCardAgreeOnSign() throws {
        let sample = try reading()
        XCTAssertEqual(
            HistoryMetric.grid.value(from: sample),
            sample.gridImportPositiveKw
        )
    }

    /// Polling at 0.5 s once filled the chart with tens of thousands of points.
    func testSamplesCloserThanTheDisplayIntervalAreDropped() throws {
        let start = Date(timeIntervalSince1970: 1_000)
        let sample = try reading()
        var buffer = HistoryBuffer()

        XCTAssertTrue(buffer.append(HistoryPoint(date: start, reading: sample)))
        XCTAssertFalse(
            buffer.append(HistoryPoint(date: start.addingTimeInterval(10), reading: sample))
        )
        XCTAssertTrue(
            buffer.append(HistoryPoint(date: start.addingTimeInterval(30), reading: sample))
        )
        XCTAssertEqual(buffer.points.count, 2)
    }

    func testPointsOlderThanTheRetentionWindowAreTrimmed() throws {
        let start = Date(timeIntervalSince1970: 1_000)
        let sample = try reading()
        var buffer = HistoryBuffer()

        XCTAssertTrue(buffer.append(HistoryPoint(date: start, reading: sample)))
        XCTAssertTrue(
            buffer.append(HistoryPoint(date: start.addingTimeInterval(30), reading: sample))
        )
        let beyondRetention = start.addingTimeInterval(HistoryBuffer.retentionInterval + 30)
        XCTAssertTrue(buffer.append(HistoryPoint(date: beyondRetention, reading: sample)))

        XCTAssertEqual(buffer.points.count, 2)
        XCTAssertEqual(buffer.points.last?.date, beyondRetention)
    }

    func testControlHistoryRetainsOnlyItsTimeWindowAfterCompaction() throws {
        let start = Date(timeIntervalSince1970: 1_000)
        let sample = try reading()
        var buffer = ControlHistoryBuffer()

        for offset in 0...2_000 {
            buffer.append(
                HistoryPoint(
                    date: start.addingTimeInterval(TimeInterval(offset)),
                    reading: sample
                )
            )
        }

        XCTAssertEqual(buffer.points.count, 1_801)
        XCTAssertEqual(buffer.points.first?.date, start.addingTimeInterval(200))
        XCTAssertEqual(buffer.points.last?.date, start.addingTimeInterval(2_000))
    }

    // MARK: Merging hub history

    private let base = Date(timeIntervalSince1970: 1_000)

    private func point(_ offset: TimeInterval, _ sample: InverterReading) -> HistoryPoint {
        HistoryPoint(date: base.addingTimeInterval(offset), reading: sample)
    }

    private func offsets(_ points: [HistoryPoint]) -> [TimeInterval] {
        points.map { $0.date.timeIntervalSince(base) }
    }

    /// The hub's backfill overlaps the samples already received live, and a
    /// point shared by both must appear once.
    func testBackfillDeduplicatesByTimestamp() throws {
        let sample = try reading()
        var control = ControlHistoryBuffer()
        control.append(point(120, sample))
        control.append(point(150, sample))
        control.merge(backfill: [point(60, sample), point(120, sample), point(90, sample), point(90, sample)])
        XCTAssertEqual(offsets(control.points), [60, 90, 120, 150])

        var long = HistoryBuffer()
        long.append(point(120, sample))
        long.append(point(180, sample))
        long.merge(backfill: [point(60, sample), point(120, sample), point(0, sample)])
        XCTAssertEqual(offsets(long.points), [0, 60, 120, 180])
    }

    func testControlMergeOrdersBackfillBeforeLivePoints() throws {
        let sample = try reading()
        var buffer = ControlHistoryBuffer()
        buffer.append(point(300, sample))
        buffer.append(point(310, sample))
        buffer.merge(backfill: [point(200, sample), point(100, sample), point(250, sample)])
        XCTAssertEqual(offsets(buffer.points), [100, 200, 250, 300, 310])

        buffer.merge(backfill: [])
        XCTAssertEqual(offsets(buffer.points), [100, 200, 250, 300, 310])
    }

    /// Retention is measured back from the newest point, so a merge cannot
    /// resurrect history older than the window the live samples have reached.
    func testControlMergeKeepsOnlyTheRetentionWindow() throws {
        let sample = try reading()
        var buffer = ControlHistoryBuffer()
        buffer.append(point(3_000, sample))
        buffer.merge(backfill: [point(0, sample), point(1_000, sample), point(1_300, sample), point(1_700, sample)])
        XCTAssertEqual(offsets(buffer.points), [1_300, 1_700, 3_000])
    }

    func testHistoryMergeOrdersDedupesAndRetainsLikeTheControlBuffer() throws {
        let sample = try reading()
        let window = HistoryBuffer.retentionInterval
        var buffer = HistoryBuffer()
        buffer.append(point(window + 3_600, sample))
        buffer.merge(
            backfill: [
                point(3_700, sample), point(0, sample), point(60, sample), point(3_700, sample),
            ]
        )
        // 0 and 60 fall outside the window measured from the newest point.
        XCTAssertEqual(offsets(buffer.points), [3_700, window + 3_600])
    }

    func testHistoryMergeThinsBackfillToTheDisplayInterval() throws {
        let sample = try reading()
        var buffer = HistoryBuffer()
        buffer.append(point(500, sample))
        buffer.merge(backfill: [point(0, sample), point(10, sample), point(40, sample)])
        // 10 is within thirty seconds of 0, as a live sample would have been.
        XCTAssertEqual(offsets(buffer.points), [0, 40, 500])
    }

    func testHistoryPointProjectsOnlyChartValues() throws {
        let sample = try reading()
        let point = HistoryPoint(date: Date(timeIntervalSince1970: 1_000), reading: sample)

        XCTAssertEqual(point.houseLoadKw, 1.58)
        XCTAssertEqual(point.batteryFlowKw, 1.72)
        XCTAssertEqual(point.gridImportPositiveKw, 0.5)
        XCTAssertNil(point.controlReason)
    }
}
