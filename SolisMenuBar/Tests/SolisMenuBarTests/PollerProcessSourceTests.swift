import SolisHubKit
import XCTest

@testable import SolisMenuBar

/// One line of the stream, as the poller writes it.
private func line(poll: Int, events: String? = nil) -> String {
    let control = events.map { message in
        """
        "voltage_control": {
          "state": "Import regulating", "action": "Holding", "reason": "inside deadband",
          "mode": "import", "emergency": false,
          "voltage_source": "meter/PCC input register, raw PDU 33251",
          "estimated_voltage_sensitivity_v_per_kw": null,
          "import_actuator": {
            "pdu_address": 43488, "resolution_w": 100, "baseline_raw": 140,
            "last_commanded_raw": 120, "last_requested_raw": 120,
            "last_write_at": null, "writes_last_hour": 0, "last_error": null
          },
          "export_actuator": {
            "pdu_address": 43074, "resolution_w": 100, "baseline_raw": 50,
            "last_commanded_raw": 50, "last_requested_raw": null,
            "last_write_at": null, "writes_last_hour": 0, "last_error": null
          },
          "export_write_validated": false,
          "recent_events": [{
            "timestamp": "2026-09-04T12:00:00+01:00",
            "state": "Import regulating", "action": "Reducing", "mode": "import",
            "message": "\(message)", "voltage_v": 216.4, "grid_kw": -11.8,
            "limit_w": 12000, "previous_limit_w": 12500, "limit_delta_w": -500
          }],
          "daily_summary": null, "recovery_note": null
        },
        """
    } ?? ""
    let text = """
        {
          "schema_version": 2, "timestamp": "2026-09-04T12:00:00+01:00", \(control)
          "device": {
            "model_code": 20, "dsp_version": 1, "hmi_version": 1,
            "protocol_version": 1, "type_definition": null, "profile_validated": false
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
            "successful_polls": \(poll), "total_failures": 0,
            "consecutive_failures": 0, "reconnects": 0
          },
          "error": null
        }
        """
    return text.replacingOccurrences(of: "\n", with: " ") + "\n"
}

final class StreamProcessorTests: XCTestCase {
    /// Short names for the results, so that an order can be compared.
    private func describe(_ results: [StreamProcessingResult]) -> [String] {
        results.map { result in
            switch result {
            case let .envelope(envelope): "sample \(envelope.health.successfulPolls)"
            case let .unsupportedSchema(version): "schema \(version)"
            case .malformed: "malformed"
            }
        }
    }

    /// The bad line used to stay at the front of the buffer, so that it was met
    /// again with every chunk and no later sample was ever shown.
    func testALineThatCannotBeReadDoesNotHideTheSamplesAfterIt() async {
        let processor = StreamProcessor()
        let first = await processor.consume(Data((line(poll: 1) + "a stray message\n").utf8))
        let second = await processor.consume(Data(line(poll: 2).utf8))
        XCTAssertEqual(describe(first), ["sample 1"])
        XCTAssertEqual(describe(second), ["sample 2"])
    }

    func testALineSplitAcrossChunksIsReadOnce() async {
        let processor = StreamProcessor()
        let bytes = Data(line(poll: 1).utf8)
        let first = await processor.consume(Data(bytes.prefix(100)))
        let second = await processor.consume(Data(bytes.dropFirst(100)) + Data("\n\n".utf8))
        let third = await processor.consume(Data(line(poll: 2).utf8))
        XCTAssertEqual(describe(first), [])
        XCTAssertEqual(describe(second), ["sample 1"])
        XCTAssertEqual(describe(third), ["sample 2"])
    }

    /// The event log is sent once, when it changes. With only the newest line
    /// of a read kept, a change in the one before it was never seen.
    func testEverySampleOfAReadIsKeptSoWhatIsSentOnceIsNotLost() async throws {
        let processor = StreamProcessor()
        let results = await processor.consume(
            Data((line(poll: 1, events: "trimmed") + line(poll: 2)).utf8)
        )
        XCTAssertEqual(describe(results), ["sample 1", "sample 2"])
        guard case let .envelope(envelope)? = results.first else { return XCTFail("no sample") }
        XCTAssertEqual(envelope.voltageControl?.recentEvents?.first?.message, "trimmed")
    }

    func testAStreamThatIsNeverUnderstoodIsReported() async {
        let processor = StreamProcessor()
        let quiet = await processor.consume(Data("one\ntwo\n".utf8))
        let reported = await processor.consume(Data("three\n".utf8))
        let recovered = await processor.consume(Data((line(poll: 1) + "four\n").utf8))
        XCTAssertEqual(describe(quiet), [])
        XCTAssertEqual(describe(reported), ["malformed"])
        XCTAssertEqual(describe(recovered), ["sample 1"])
    }

    func testAnEndlessLineIsDroppedAndTheNextOneRead() async {
        let processor = StreamProcessor()
        let endless = await processor.consume(Data(repeating: 0x20, count: (1 << 20) + 1))
        let next = await processor.consume(Data(("tail\n" + line(poll: 1)).utf8))
        XCTAssertEqual(describe(endless), ["malformed"])
        XCTAssertEqual(describe(next), ["sample 1"])
    }

    func testANewerSchemaIsNamedEvenWhenItNoLongerDecodes() async {
        let processor = StreamProcessor()
        let results = await processor.consume(Data("{\"schema_version\": 3}\n".utf8))
        XCTAssertEqual(describe(results), ["schema 3"])
    }
}

@MainActor
final class PollerArgumentTests: XCTestCase {
    private static let refinements = [
        "--battery-first-kw", "--battery-first-until-percent", "--ev-first-kw", "--ev-share-percent",
    ]

    private func configuration() throws -> MonitorConfiguration {
        var configuration = MonitorConfiguration.form(try temporaryDefaults(prefix: "solis-arguments"))
        configuration.dynamicVoltageEnabled = true
        configuration.hypervoltEnabled = true
        return configuration
    }

    /// The value that follows each refinement's flag, for those passed.
    private func passed(_ configuration: MonitorConfiguration) -> [String: String] {
        let arguments = PollerProcessSource.arguments(for: configuration)
        var values: [String: String] = [:]
        for flag in Self.refinements {
            guard let index = arguments.firstIndex(of: flag) else { continue }
            values[flag] = arguments[index + 1]
        }
        return values
    }

    /// An older solis-poll does not know these flags and would not start.
    func testRefinementsAtTheirDefaultsAreNotPassed() throws {
        let configuration = try configuration()
        XCTAssertEqual(passed(configuration), [:])
        let arguments = PollerProcessSource.arguments(for: configuration)
        let index = try XCTUnwrap(arguments.firstIndex(of: "--ev-priority"))
        XCTAssertEqual(arguments[index + 1], "battery")
    }

    func testEachRefinementIsPassedOnceItIsSet() throws {
        var configuration = try configuration()
        configuration.batteryFirstKw = 3
        XCTAssertEqual(passed(configuration), ["--battery-first-kw": "3.0"])
        configuration.batteryFirstUntilPercent = 80
        configuration.evFirstKw = 4.5
        configuration.evSharePercent = 40
        XCTAssertEqual(
            passed(configuration),
            [
                "--battery-first-kw": "3.0", "--battery-first-until-percent": "80",
                "--ev-first-kw": "4.5", "--ev-share-percent": "40",
            ]
        )
    }

    func testNothingAboutTheOrderIsPassedWithoutACharger() throws {
        var configuration = try configuration()
        configuration.batteryFirstKw = 3
        configuration.hypervoltEnabled = false
        XCTAssertEqual(passed(configuration), [:])
        XCTAssertFalse(PollerProcessSource.arguments(for: configuration).contains("--ev-priority"))
    }
}

/// PollerProcessSource against a shell script standing in for solis-poll.
@MainActor
final class PollerProcessSourceTests: XCTestCase {
    private final class EventLog {
        var statuses: [TelemetryStatus] = []
        var polls: [Int] = []
        var messages: [String?] = []
    }

    private func makeSource(
        script: String, restorationTimeout: TimeInterval
    ) throws -> (PollerProcessSource, EventLog) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("solis-poll-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock {
            try? FileManager.default.removeItem(at: directory)
        }
        let executable = directory.appendingPathComponent("solis-poll")
        try Data("#!/bin/sh\n\(script)\n".utf8).write(to: executable)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o755], ofItemAtPath: executable.path
        )
        setenv("SOLIS_POLL_PATH", executable.path, 1)
        addTeardownBlock {
            unsetenv("SOLIS_POLL_PATH")
        }

        let defaults = try temporaryDefaults(prefix: "solis-poller")
        defaults.set("192.0.2.1", forKey: "host")
        let configuration = try XCTUnwrap(MonitorConfiguration.stored(defaults))
        let source = PollerProcessSource(
            configuration: configuration, restorationTimeout: restorationTimeout
        ) { true }
        let log = EventLog()
        let events = source.events
        Task {
            for await event in events {
                switch event {
                case let .envelope(envelope): log.polls.append(envelope.health.successfulPolls)
                case let .status(status): log.statuses.append(status)
                case let .shutdownMessage(message): log.messages.append(message)
                default: break
                }
            }
        }
        return (source, log)
    }

    private func wait(
        upTo seconds: TimeInterval = 5, until condition: () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(seconds)
        while !condition(), Date() < deadline {
            try await Task.sleep(nanoseconds: 20_000_000)
        }
    }

    func testSamplesArriveInOrderAndAStrayLineIsSkipped() async throws {
        let samples = (1...20).map { line(poll: $0) }.joined()
        let (source, log) = try makeSource(
            script: "cat <<'END'\n\(samples)a stray message\n\(line(poll: 21))END\nexec sleep 30",
            restorationTimeout: 5
        )
        source.start()
        try await wait { log.polls.count >= 21 }
        XCTAssertEqual(log.polls, Array(1...21))
        let stopped = await source.stop()
        XCTAssertTrue(stopped)
    }

    /// A poller that outlasted the wait was kept, but nothing listened for its
    /// end, so the app went on saying that restoration was pending.
    func testAPollerThatFinishesRestoringLateIsReportedStopped() async throws {
        let (source, log) = try makeSource(
            script: """
                trap 'sleep 1; echo "voltage control shutdown: restore deferred" >&2; sleep 0.5; exit 0' TERM
                printf '%s' '\(line(poll: 1))'
                echo
                while true; do sleep 0.1; done
                """,
            restorationTimeout: 0.3
        )
        source.start()
        try await wait { !log.polls.isEmpty }
        XCTAssertEqual(log.polls, [1])

        let stopped = await source.stop()
        XCTAssertFalse(stopped)
        try await wait { log.statuses.last == .stopped }
        XCTAssertEqual(log.statuses.last, .stopped)
        XCTAssertEqual(log.messages.last, "voltage control shutdown: restore deferred")

        // Nothing brings it back by itself, and stopping again is complete.
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(log.polls, [1])
        let stoppedAgain = await source.stop()
        XCTAssertTrue(stoppedAgain)
    }
}
