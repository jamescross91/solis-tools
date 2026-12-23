import Foundation
import SolisHubKit

enum StreamProcessingResult: Sendable {
    case envelope(StreamEnvelope)
    case unsupportedSchema(Int)
    case malformed
}

/// Turns the poller's stdout into envelopes, one line at a time. Its chunks
/// must arrive in the order they were read; `launch` sees to that.
actor StreamProcessor {
    private var buffer = Data()
    private var malformedInARow = 0

    /// One stray line on stdout is skipped without a word. This many with no
    /// sample between them is a stream that is not being understood.
    static let toleratedMalformedLines = 3
    private static let maximumLineBytes = 1 << 20

    /// Everything the chunk completed, in order. Each envelope counts, not
    /// only the newest: the event log, the Octopus plan and the configuration
    /// are sent once, in whichever sample they changed.
    func consume(_ data: Data) -> [StreamProcessingResult] {
        buffer.append(data)
        var results: [StreamProcessingResult] = []
        while let newline = buffer.firstIndex(of: 0x0A) {
            let line = Data(buffer[buffer.startIndex..<newline])
            // Taken out before it is read, so that a line that cannot be read
            // is not met again on every later chunk.
            buffer.removeSubrange(buffer.startIndex...newline)
            guard !line.isEmpty else { continue }
            do {
                results.append(.envelope(try StreamDecoder.decode(line)))
                malformedInARow = 0
            } catch let StreamError.unsupportedSchema(version) {
                results.append(.unsupportedSchema(version))
                return results
            } catch {
                malformedInARow += 1
                if malformedInARow >= Self.toleratedMalformedLines {
                    results.append(.malformed)
                }
            }
        }
        if buffer.count > Self.maximumLineBytes {
            buffer.removeAll(keepingCapacity: false)
            results.append(.malformed)
        }
        return results
    }
}

/// Direct mode: this Mac runs `solis-poll --stream-json` as a child process.
/// This is the code that used to live in MonitorStore, moved rather than
/// rewritten, so Direct mode behaves as it always has. Where MonitorStore
/// used to set its own state, this yields an event instead.
///
/// Never constructed in Hub mode; see ConnectionPolicy.
@MainActor
final class PollerProcessSource: TelemetrySource {
    let events: AsyncStream<TelemetryEvent>

    private let continuation: AsyncStream<TelemetryEvent>.Continuation
    private let configuration: MonitorConfiguration
    /// Asked before every launch, including each restart after a crash, so the
    /// hub-detected guard also holds back a retry that would otherwise bring
    /// up a second controller.
    private let canLaunch: @MainActor () -> Bool

    private var process: Process?
    private var inputPipe: Pipe?
    private var outputPipe: Pipe?
    private var errorPipe: Pipe?
    private var errorBuffer = Data()
    private var retryTask: Task<Void, Never>?
    private var shouldRun = false
    /// A launch the hub-detected guard refused. Only a held launch may be
    /// resumed by a hub decision; resuming any other would skip the crash
    /// backoff.
    private var heldForHub = false
    private var retryAttempt = 0
    private var terminationRequested = false
    private var streamProcessor: StreamProcessor?
    private var chunkInput: AsyncStream<Data>.Continuation?
    private var dashboardVisible = false

    private static let maximumBufferedBytes = 1 << 20
    private static let maximumRetryDelay: TimeInterval = 60
    /// Putting one captured limit back takes a poller about 12 s, and it may
    /// first wait 11 s for a refresh from Octopus to finish.
    private let restorationTimeout: TimeInterval

    init(
        configuration: MonitorConfiguration,
        restorationTimeout: TimeInterval = 25,
        canLaunch: @escaping @MainActor () -> Bool
    ) {
        self.restorationTimeout = restorationTimeout
        let (stream, continuation) = makeTelemetryStream()
        events = stream
        self.continuation = continuation
        self.configuration = configuration
        self.canLaunch = canLaunch
    }

    func start() {
        shouldRun = true
        launch()
    }

    /// The person has decided about a detected hub. Launches only if nothing
    /// is running already and a launch was being held back.
    func resumeAfterHubDecision() {
        guard shouldRun, heldForHub, process == nil else { return }
        retryTask?.cancel()
        retryTask = nil
        launch()
    }

    /// Tell the poller whether anyone is looking, so it can slow its cadence
    /// while the popover is closed and nothing is being regulated.
    func setAttention(_ visible: Bool) {
        dashboardVisible = visible
        sendAttention()
    }

    private func sendAttention() {
        guard let handle = inputPipe?.fileHandleForWriting else { return }
        let line = Data("attention \(dashboardVisible ? "on" : "off")\n".utf8)
        // A poller that has just exited leaves a broken pipe. SIGPIPE is
        // ignored at launch, so that surfaces here as an error to drop, and
        // the restart path sends the state again.
        try? handle.write(contentsOf: line)
    }

    func stop() async -> Bool {
        let stopped = await stopAndWaitForRestoration()
        if stopped {
            continuation.finish()
        }
        return stopped
    }

    private func emit(_ event: TelemetryEvent) {
        continuation.yield(event)
    }

    private func clearStoppedProcess() {
        shouldRun = false
        heldForHub = false
        retryTask?.cancel()
        retryTask = nil
        outputPipe?.fileHandleForReading.readabilityHandler = nil
        errorPipe?.fileHandleForReading.readabilityHandler = nil
        process?.terminationHandler = nil
        process = nil
        terminationRequested = false
        inputPipe = nil
        outputPipe = nil
        errorPipe = nil
        errorBuffer.removeAll(keepingCapacity: true)
        streamProcessor = nil
        chunkInput?.finish()
        chunkInput = nil
        emit(.status(.stopped))
    }

    private func stopAndWaitForRestoration() async -> Bool {
        shouldRun = false
        retryTask?.cancel()
        retryTask = nil
        if let running = process, running.isRunning {
            // SIGTERM is handled by the poller, which ownership-checks and
            // restores captured limits before closing its one Modbus session.
            running.terminationHandler = nil
            emit(.status(.degraded(nil)))
            emit(.shutdownMessage("Stopping control and checking baseline restoration…"))
            if !terminationRequested {
                terminationRequested = true
                running.terminate()
            }
            let deadline = Date().addingTimeInterval(restorationTimeout)
            while running.isRunning {
                if Date() >= deadline {
                    // Nobody is waiting for it any more, so it has to say
                    // itself when it has finished. It is only ever tidied up
                    // after: what replaces it is the person's choice.
                    running.terminationHandler = { [weak self] terminated in
                        let finished = ObjectIdentifier(terminated)
                        Task { @MainActor [weak self] in
                            self?.retainedPollerFinished(finished)
                        }
                    }
                    // Finished while that was being set: nothing calls it then.
                    guard running.isRunning else { break }
                    emit(.status(.failed("Restoration is still pending. The poller is retained; try stopping again.")))
                    emit(.shutdownMessage("Restoration is still pending; the poller has not been replaced."))
                    return false
                }
                try? await Task.sleep(nanoseconds: 100_000_000)
            }
            reportRestoration()
        }
        clearStoppedProcess()
        return true
    }

    private func retainedPollerFinished(_ finished: ObjectIdentifier) {
        guard let process, ObjectIdentifier(process) == finished else { return }
        reportRestoration()
        clearStoppedProcess()
    }

    /// What the poller said about putting the limits back, or nothing when it
    /// had nothing to report.
    private func reportRestoration() {
        let diagnostics = String(data: errorBuffer, encoding: .utf8) ?? ""
        emit(.shutdownMessage(diagnostics.components(separatedBy: .newlines).last {
            $0.contains("voltage control shutdown:") && ($0.contains("deferred") || $0.contains("failed"))
        }))
    }

    private func launch() {
        guard shouldRun else { return }
        guard canLaunch() else {
            heldForHub = true
            emit(.status(.degraded(
                "A solis-hub is on this network. Choose how to continue before this Mac starts its own poller."
            )))
            return
        }
        heldForHub = false
        guard let path = locatePoller() else {
            emit(.status(.failed(
                "solis-poll was not found. Install or upgrade solis-tools with Homebrew."
            )))
            // A Homebrew upgrade replaces the binary, so this is often temporary.
            scheduleRetry()
            return
        }

        emit(.executablePath(path))
        emit(.status(.connecting))
        // Each run sends its plan (or null when Octopus is off) first; a
        // plan from an earlier run must not survive a settings change.
        emit(.runStarted)
        errorBuffer.removeAll(keepingCapacity: true)

        let process = Process()
        let input = Pipe()
        let output = Pipe()
        let errors = Pipe()
        let streamProcessor = StreamProcessor()
        self.streamProcessor = streamProcessor
        self.chunkInput?.finish()
        process.executableURL = URL(fileURLWithPath: path)
        process.arguments = Self.arguments(for: configuration)
        process.standardInput = input
        process.standardOutput = output
        process.standardError = errors

        // One reader for the whole run. A task for each chunk does not promise
        // to run them in order, and a line is often split across two.
        var captured: AsyncStream<Data>.Continuation?
        let chunks = AsyncStream<Data> { captured = $0 }
        let chunkInput = captured!
        self.chunkInput = chunkInput
        Task(priority: .utility) { [weak self, streamProcessor] in
            for await chunk in chunks {
                for result in await streamProcessor.consume(chunk) {
                    self?.handle(result, from: streamProcessor)
                }
            }
        }
        output.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            guard !data.isEmpty else {
                // End of file. The handler would be called again at once, and
                // for ever, for as long as it is installed.
                handle.readabilityHandler = nil
                chunkInput.finish()
                return
            }
            chunkInput.yield(data)
        }
        errors.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else {
                handle.readabilityHandler = nil
                return
            }
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.errorBuffer.append(data)
                if self.errorBuffer.count > Self.maximumBufferedBytes {
                    // Keep the tail: the last thing written before it died is
                    // what explains why.
                    self.errorBuffer.removeFirst(
                        self.errorBuffer.count - Self.maximumBufferedBytes
                    )
                }
            }
        }
        process.terminationHandler = { [weak self] terminated in
            let status = terminated.terminationStatus
            Task { @MainActor [weak self] in
                self?.processTerminated(status: status)
            }
        }

        self.process = process
        inputPipe = input
        outputPipe = output
        errorPipe = errors
        do {
            try process.run()
            sendAttention()
        } catch {
            emit(.status(.failed("Could not start solis-poll: \(error.localizedDescription)")))
            scheduleRetry()
        }
    }

    static func arguments(for configuration: MonitorConfiguration) -> [String] {
        var result = [
            "--host", configuration.host,
            "--port", String(configuration.port),
            "--slave", String(configuration.slave),
            "--interval", String(configuration.interval),
            "--slow-interval", String(configuration.slowInterval),
            "--idle-interval", String(configuration.idleInterval),
            "--meter-voltage",
            "--stream-json",
        ]
        if configuration.pvEnabled {
            result.append("--pv")
        }
        if configuration.dynamicVoltageEnabled {
            let stateDirectory = FileManager.default.urls(
                for: .applicationSupportDirectory, in: .userDomainMask
            )[0].appendingPathComponent("SolisTools", isDirectory: true)
            result.append(contentsOf: [
                "--dynamic-voltage-control",
                configuration.dynamicImportEnabled
                    ? "--dynamic-import-control" : "--no-dynamic-import-control",
                "--minimum-voltage", String(configuration.minimumVoltage),
                "--maximum-voltage", String(configuration.maximumVoltage),
                "--voltage-safety-margin", String(configuration.voltageSafetyMargin),
                "--voltage-deadband", String(configuration.voltageDeadband),
                "--maximum-import-kw", String(configuration.maximumImportKw),
                "--import-headroom-kw", String(configuration.importHeadroomKw),
                "--export-headroom-kw", String(configuration.exportHeadroomKw),
                "--maximum-export-kw", String(configuration.maximumExportKw),
                "--site-export-permission-kw", String(configuration.siteExportPermissionKw),
                "--increase-step-w", String(configuration.increaseStepW),
                "--reduction-step-w", String(configuration.reductionStepW),
                "--near-limit-reduction-w", String(configuration.nearLimitReductionW),
                "--emergency-reduction-w", String(configuration.emergencyReductionW),
                "--control-settle-time", String(configuration.controlSettleTime),
                "--control-activation-delay", String(configuration.controlActivationDelay),
                "--control-deactivation-delay", String(configuration.controlDeactivationDelay),
                "--import-activation-kw", String(configuration.importActivationKw),
                "--export-activation-kw", String(configuration.exportActivationKw),
                "--minimum-write-interval", String(configuration.minimumWriteInterval),
                "--control-journal",
                stateDirectory.appendingPathComponent("voltage-control-journal.json").path,
                "--voltage-history-db",
                stateDirectory.appendingPathComponent("voltage-history.sqlite3").path,
            ])
            if configuration.dynamicExportEnabled {
                result.append("--dynamic-export-control")
            }
            if configuration.hypervoltEnabled {
                result.append(contentsOf: ["--hypervolt-enable", "--ev-priority", configuration.evPriority])
                result.append(contentsOf: chargeOrderRefinements(configuration))
                if !configuration.hypervoltCredentialsPath.isEmpty {
                    result.append(contentsOf: [
                        "--hypervolt-credentials", configuration.hypervoltCredentialsPath,
                    ])
                }
            }
            if configuration.octopusEnabled {
                result.append("--octopus-enable")
                if !configuration.octopusCredentialsPath.isEmpty {
                    result.append(contentsOf: [
                        "--octopus-credentials", configuration.octopusCredentialsPath,
                    ])
                }
            }
        }
        return result
    }

    /// Only what is set: a solis-poll older than this app refuses a flag it
    /// does not know, and would then not start at all.
    private static func chargeOrderRefinements(_ configuration: MonitorConfiguration) -> [String] {
        var result: [String] = []
        if configuration.batteryFirstKw != ChargeOrderSettings.noLimitKw {
            result.append(contentsOf: ["--battery-first-kw", String(configuration.batteryFirstKw)])
        }
        if configuration.batteryFirstUntilPercent != ChargeOrderSettings.alwaysPercent {
            result.append(contentsOf: [
                "--battery-first-until-percent", String(configuration.batteryFirstUntilPercent),
            ])
        }
        if configuration.evFirstKw != ChargeOrderSettings.noLimitKw {
            result.append(contentsOf: ["--ev-first-kw", String(configuration.evFirstKw)])
        }
        if configuration.evSharePercent != ChargeOrderSettings.noSharePercent {
            result.append(contentsOf: ["--ev-share-percent", String(configuration.evSharePercent)])
        }
        return result
    }

    private func locatePoller() -> String? {
        ExecutableLocator.locate(named: "solis-poll", environmentOverride: "SOLIS_POLL_PATH")
    }

    private func handle(_ result: StreamProcessingResult, from processor: StreamProcessor) {
        // A line still being read when its run ended says nothing about now.
        guard processor === streamProcessor else { return }
        switch result {
        case let .envelope(envelope):
            retryAttempt = 0
            emit(.envelope(envelope))
        case let .unsupportedSchema(version):
            emit(.unsupportedSchema(version))
        case .malformed:
            emit(.status(.degraded(nil)))
        }
    }

    private func processTerminated(status: Int32) {
        outputPipe?.fileHandleForReading.readabilityHandler = nil
        errorPipe?.fileHandleForReading.readabilityHandler = nil
        process = nil
        inputPipe = nil
        outputPipe = nil
        errorPipe = nil
        streamProcessor = nil
        chunkInput?.finish()
        chunkInput = nil
        guard shouldRun else { return }
        let message = String(data: errorBuffer, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        emit(.status(.failed(
            message?.isEmpty == false
                ? message!
                : "solis-poll stopped unexpectedly (exit status \(status))."
        )))
        scheduleRetry()
    }

    private func scheduleRetry() {
        guard shouldRun else { return }
        retryTask?.cancel()
        let delay = min(Self.maximumRetryDelay, pow(2, Double(min(retryAttempt, 6))) * 2)
        retryAttempt += 1
        retryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else { return }
            self?.launch()
        }
    }
}
