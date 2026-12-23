import SolisHubKit
import SwiftUI

/// Which hub settings and sign-ins go to: its addresses and its credentials.
///
/// Two targets are the same hub when those match. The Bonjour results are
/// carried only to work out the addresses: a discovered hub resolving, or its
/// address changing, alters how it is reached, not which hub it is.
struct HubAdminTarget: Equatable {
    let connection: HubConnectionSettings
    let auth: HubAuth
    var discovered: [DiscoveredHub] = []

    var candidates: [HubEndpoint] {
        HubEndpointSelector.candidates(settings: connection, discovered: discovered)
    }

    static func == (lhs: HubAdminTarget, rhs: HubAdminTarget) -> Bool {
        lhs.connection == rhs.connection && lhs.auth == rhs.auth
    }
}

/// The hub's control settings and its Hypervolt and Octopus sign-ins, read
/// from and written to the hub's /v1/settings API.
///
/// Edits are made to a draft and sent only when the person applies them,
/// because applying most of them restarts the hub's poller: it restores the
/// inverter's limits first, then starts again with the new settings.
///
/// Everything here belongs to the hub it was loaded from. When the address or
/// token in the form changes, it is all dropped and read again, and nothing is
/// sent anywhere until it has been: settings or a password meant for one hub
/// must never reach another.
@MainActor
final class HubControlModel: ObservableObject {
    enum LoadState: Equatable {
        case idle
        /// Known only by its Bonjour advertisement, which has not yet given an
        /// address.
        case searching
        case loading
        case loaded
        case failed(String)
    }

    enum ActionState: Equatable {
        case idle
        case running
        case succeeded(String)
        case failed(String)
    }

    @Published private(set) var loadState: LoadState = .idle
    /// What the hub last reported, settings and sign-ins alike.
    @Published private(set) var state: HubSettingsState?
    @Published var draft: HubControlSettings = .placeholder {
        didSet { draftChanged() }
    }
    /// What is typed in the form's number fields.
    @Published var entries = FigureEntries()
    /// Whether the advanced settings are open.
    @Published var showsAdvanced = false {
        didSet { entries.setUsable(usableFigures) }
    }
    /// The hub did not answer when it was read again before applying.
    @Published private var couldNotReadAgain = false
    /// Says that the hub's settings turned out to have been changed elsewhere
    /// and the edit is now on top of those. Nothing is applied until the person
    /// has seen that and clicked again.
    @Published private(set) var changedElsewhere: String?
    @Published private(set) var applyState: ActionState = .idle
    @Published private(set) var hypervoltState: ActionState = .idle
    @Published private(set) var octopusState: ActionState = .idle

    @Published var hypervoltEmail = ""
    @Published var hypervoltPassword = ""
    @Published var octopusAPIKey = ""
    @Published var octopusAccount = ""
    @Published var octopusDevice = ""

    /// The hub `state`, `draft` and `client` belong to.
    private(set) var loadedTarget: HubAdminTarget?
    private var client: HubAdminClient?
    private var generation = 0
    /// The generation of a save the hub has not answered yet.
    private var savingGeneration: Int?
    private var isSaving: Bool { savingGeneration == generation }
    /// The last load was cancelled half way, so it will never report back. The
    /// view cancels one whenever what it follows changes.
    private var loadCancelled = false
    private let transport: any HubHTTPTransport

    init(transport: any HubHTTPTransport = URLSessionHTTPTransport()) {
        self.transport = transport
    }

    var hasChanges: Bool {
        guard let state else { return false }
        return draft != state.settings
    }

    /// How to ask before the draft is applied; nil before anything is loaded.
    var applyPrompt: HubApplyPrompt? {
        state?.applyPrompt(for: draft, couldNotReadAgain: couldNotReadAgain)
    }

    /// What to correct before the draft can be applied, or nil.
    var problem: String? {
        if let unread = entries.problem {
            return unread
        }
        guard draft.minimumVoltage < draft.maximumVoltage else {
            return "The minimum voltage must be below the maximum."
        }
        return draft.chargeOrder.problem
    }

    var canApply: Bool {
        hasChanges && applyState != .running && problem == nil
    }

    var canRevert: Bool {
        (hasChanges || entries.problem != nil) && applyState != .running
    }

    /// What came of applying, for the form to show. "Saved. In use now." says
    /// so of what is on screen, so it goes while that is something else.
    var applyOutcome: ActionState {
        guard case .succeeded = applyState else { return applyState }
        return hasChanges || entries.problem != nil ? .idle : applyState
    }

    private var usableFigures: Set<FigureGroup> {
        FigureGroup.usable(
            control: draft.dynamicVoltageEnabled, advanced: showsAdvanced,
            charger: draft.hypervoltEnabled, order: draft.chargeOrder
        )
    }

    private func draftChanged() {
        var tidied = draft
        tidied.putBackUnusableFigures(saved: state?.settings)
        // Only when it differs, or this would call itself for ever.
        if tidied != draft {
            draft = tidied
        }
        entries.setUsable(usableFigures)
    }

    /// Replaces the draft and whatever was being typed into it.
    private func replaceDraft(with settings: HubControlSettings) {
        entries.clear()
        draft = settings
    }

    var endpointLabel: String? {
        client.map { $0.endpoint.kind.label }
    }

    /// True when what is shown was read from `target`, so acting on it is safe.
    func isCurrent(for target: HubAdminTarget?) -> Bool {
        client != nil && target != nil && target == loadedTarget
    }

    /// Follows the form: a different hub drops everything shown for the old one.
    func targetChanged(to target: HubAdminTarget?) async {
        guard target != loadedTarget || loadState == .idle || target == nil else {
            // The form is being opened again on what was read before.
            if loadState == .loaded, applyState != .running {
                if !hasChanges { changedElsewhere = nil }
                await readAgain()
            }
            return
        }
        forget()
        await load(from: target)
    }

    /// The hub's address was found or has moved. Only while there is nothing
    /// loaded: settings on screen may hold an edit, and a new address is not a
    /// new hub.
    func addressesFound(for target: HubAdminTarget?) async {
        switch loadState {
        case .searching, .failed: break
        // Another address arriving cancels a load that an earlier one began.
        case .loading where loadCancelled: break
        case .idle, .loading, .loaded: return
        }
        guard let target, !target.candidates.isEmpty else { return }
        await load(from: target)
    }

    func load(from target: HubAdminTarget?) async {
        guard let target else {
            forget()
            loadState = .failed("Enter the hub address and token above first.")
            return
        }
        guard !target.candidates.isEmpty else {
            forget()
            loadState = .searching
            return
        }
        generation += 1
        let mine = generation
        loadCancelled = false
        loadState = .loading
        do {
            let (client, state) = try await HubAdminClient.connect(
                candidates: target.candidates, auth: target.auth, transport: transport
            )
            // A newer load, for this hub or another, has started since.
            guard mine == generation else { return }
            self.client = client
            self.state = state
            loadedTarget = target
            couldNotReadAgain = false
            changedElsewhere = nil
            replaceDraft(with: state.settings)
            applyState = .idle
            loadState = .loaded
        } catch {
            guard mine == generation else { return }
            guard !Task.isCancelled else {
                loadCancelled = true
                return
            }
            forget()
            loadState = .failed(error.localizedDescription)
        }
    }

    private func forget() {
        generation += 1
        client = nil
        state = nil
        loadedTarget = nil
        couldNotReadAgain = false
        changedElsewhere = nil
        replaceDraft(with: .placeholder)
        loadState = .idle
        applyState = .idle
        hypervoltState = .idle
        octopusState = .idle
    }

    /// The client for `target`, or nil, with `fail` told why, when what is on
    /// screen came from another hub.
    private func client(for target: HubAdminTarget?, fail: (String) -> Void) -> HubAdminClient? {
        guard isCurrent(for: target), let client else {
            fail("The hub address or token has changed. Wait for its settings to load, then try again.")
            return nil
        }
        return client
    }

    /// Shows what the hub says now. An edit is moved onto its settings.
    private func take(_ later: HubSettingsState) {
        guard let before = state else { return }
        let moved = before.movingEdit(draft, onto: later)
        state = later
        couldNotReadAgain = false
        guard later.settings != before.settings else { return }
        replaceDraft(with: moved.draft)
        changedElsewhere = moved.notice
        // What it says was in use may not be any more.
        if case .succeeded = applyState {
            applyState = .idle
        }
    }

    /// Asks the hub for its settings again, for a form that may have been
    /// loaded for weeks. False when the hub did not answer.
    @discardableResult
    private func readAgain() async -> Bool {
        guard let client else { return false }
        let mine = generation
        let before = state
        let later = try? await client.settings()
        // A save or another load knows better, whether or not it is done.
        guard mine == generation, !isSaving, let state, state.settings == before?.settings else { return true }
        guard let later else { return false }
        // And so does a sign-in that finished meanwhile, about the accounts.
        take(state == before ? later : later.takingLiveSettings(from: state))
        return true
    }

    /// How to ask before applying the draft, from what the hub says now, or nil
    /// when it is not to be applied: there is nothing to apply after all, or
    /// what was on screen at the click is not what would be sent.
    func prepareToApply(for target: HubAdminTarget?) async -> HubApplyPrompt? {
        guard client(for: target, fail: { applyState = .failed($0) }) != nil else { return nil }
        guard canApply else { return nil }
        let clicked = draft
        let mine = generation
        changedElsewhere = nil
        applyState = .running
        let answered = await readAgain()
        guard mine == generation else { return nil }
        couldNotReadAgain = !answered
        applyState = .idle
        guard changedElsewhere == nil else { return nil }
        // The fields stay open during the read, and 1 is typed on the way to 12.
        guard draft == clicked else {
            applyState = .failed("Not applied: a setting was changed while the hub was being asked. Apply again.")
            return nil
        }
        return canApply ? applyPrompt : nil
    }

    func apply(for target: HubAdminTarget?) async {
        guard let client = client(for: target, fail: { applyState = .failed($0) }) else { return }
        // Found out since the person was asked, so they have yet to see it.
        guard changedElsewhere == nil else { return }
        if let problem {
            applyState = .failed(problem)
            return
        }
        let settings = draft
        let previous = state?.settings ?? settings
        let mine = generation
        // A field cleared from here on goes back to the figure being sent. Its
        // text remembered the one from before, which would come back as an edit.
        let typed = entries
        entries.clear()
        savingGeneration = mine
        applyState = .running
        do {
            let state = try await client.save(settings)
            guard mine == generation else { return }
            savingGeneration = nil
            self.state = state
            couldNotReadAgain = false
            // Anything typed while the hub was answering stays, as an edit.
            draft = draft.movingEdit(from: settings, onto: state.settings)
            applyState = .succeeded(state.saveConfirmation(replacing: previous))
        } catch {
            guard mine == generation else { return }
            savingGeneration = nil
            entries.putBack(typed)
            applyState = .failed(error.localizedDescription)
        }
    }

    func revert() {
        if let state {
            replaceDraft(with: state.settings)
        }
        changedElsewhere = nil
        applyState = .idle
    }

    func signInToHypervolt(for target: HubAdminTarget?) async {
        guard let client = client(for: target, fail: { hypervoltState = .failed($0) }) else { return }
        let email = hypervoltEmail.trimmingCharacters(in: .whitespaces)
        let password = hypervoltPassword
        // Cleared at once, so the password is held only for the one request.
        hypervoltPassword = ""
        let mine = generation
        hypervoltState = .running
        do {
            let state = try await client.signInToHypervolt(email: email, password: password)
            guard mine == generation else { return }
            accountsChanged(state)
            hypervoltState = .succeeded(Self.confirmation(state, service: "Hypervolt"))
        } catch {
            guard mine == generation else { return }
            hypervoltState = .failed(error.localizedDescription)
        }
    }

    func signInToOctopus(for target: HubAdminTarget?) async {
        guard let client = client(for: target, fail: { octopusState = .failed($0) }) else { return }
        let key = octopusAPIKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let account = octopusAccount.trimmingCharacters(in: .whitespacesAndNewlines)
        let device = octopusDevice.trimmingCharacters(in: .whitespacesAndNewlines)
        octopusAPIKey = ""
        let mine = generation
        octopusState = .running
        do {
            let state = try await client.signInToOctopus(
                apiKey: key,
                account: account.isEmpty ? nil : account,
                device: device.isEmpty ? nil : device
            )
            guard mine == generation else { return }
            accountsChanged(state)
            octopusState = .succeeded(Self.confirmation(state, service: "Octopus"))
        } catch {
            guard mine == generation else { return }
            octopusState = .failed(error.localizedDescription)
        }
    }

    /// A sign-in answers with the whole settings state, as a read does.
    private func accountsChanged(_ updated: HubSettingsState) {
        if isSaving {
            state = state?.takingLiveSettings(from: updated)
        } else {
            take(updated)
        }
    }

    private static func confirmation(_ state: HubSettingsState, service: String) -> String {
        let restart = state.restarted == true ? " The hub's poller is restarting to use it." : ""
        return "Signed in to \(service) on the hub.\(restart)"
    }
}

extension HubControlSettings {
    /// Only fills the form until the hub's own settings arrive; never sent,
    /// because nothing can be applied before a load succeeds.
    static let placeholder = HubControlSettings(
        dynamicVoltageEnabled: false,
        dynamicImportEnabled: true,
        dynamicExportEnabled: false,
        minimumVoltage: 215,
        maximumVoltage: 258,
        voltageSafetyMargin: 1.5,
        voltageDeadband: 0.75,
        maximumImportKw: 14,
        importHeadroomKw: 2,
        exportHeadroomKw: 1,
        maximumExportKw: 10,
        siteExportPermissionKw: 10,
        increaseStepW: 200,
        reductionStepW: 500,
        nearLimitReductionW: 1_000,
        emergencyReductionW: 2_000,
        controlSettleTime: 5,
        controlActivationDelay: 5,
        controlDeactivationDelay: 10,
        importActivationKw: 1,
        exportActivationKw: 0.5,
        minimumWriteInterval: 5,
        hypervoltEnabled: false,
        evPriority: "battery",
        octopusEnabled: false
    )
}

struct HubControlSettingsSection: View {
    @ObservedObject var model: HubControlModel
    @ObservedObject var hubSettings: HubSettingsModel
    @State private var confirmingApply = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            header
            switch model.loadState {
            case .idle, .loading:
                if model.loadState == .loading {
                    ProgressView("Reading the hub's settings")
                        .controlSize(.small)
                }
            case .searching:
                ProgressView("Looking for the hub on this network")
                    .controlSize(.small)
            case let .failed(message):
                Label(message, systemImage: "exclamationmark.triangle")
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            case .loaded where !model.isCurrent(for: hubSettings.adminTarget):
                ProgressView("Reading the new hub's settings")
                    .controlSize(.small)
            case .loaded:
                controlForm
                Divider()
                hypervoltSection
                Divider()
                octopusSection
            }
        }
        // Restarts whenever the hub in the form changes; the pause lets typing
        // finish before a hub is asked for anything.
        .task(id: hubSettings.adminTarget) {
            try? await Task.sleep(nanoseconds: 600_000_000)
            guard !Task.isCancelled else { return }
            await model.targetChanged(to: hubSettings.adminTarget)
        }
        // An address Bonjour has found since. Not the typed ones: those are
        // the hub in the form, which the task above follows.
        .task(id: discoveredAddresses) {
            try? await Task.sleep(nanoseconds: 600_000_000)
            guard !Task.isCancelled else { return }
            await model.addressesFound(for: hubSettings.adminTarget)
        }
        .confirmationDialog(
            "Apply these settings to the hub?",
            isPresented: $confirmingApply,
            titleVisibility: .visible
        ) {
            Button(applyLabel) {
                apply()
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(model.applyPrompt?.warning ?? "")
        }
    }

    private var discoveredAddresses: [URL?] {
        let hubs: [DiscoveredHub] = hubSettings.discovered
        return hubs.map(\.url)
    }

    private var applyLabel: String {
        let prompt: HubApplyPrompt? = model.applyPrompt
        return prompt?.label ?? "Apply"
    }

    private func apply() {
        let target = hubSettings.adminTarget
        Task { await model.apply(for: target) }
    }

    /// A change the running poller takes up goes straight in: there is no
    /// restart to agree to, and the order is something people flip often. The
    /// hub has then just said that its settings are the ones on screen.
    private func confirmOrApply() {
        let target = hubSettings.adminTarget
        Task {
            guard let prompt = await model.prepareToApply(for: target) else { return }
            if prompt.warning == nil {
                await model.apply(for: target)
            } else {
                confirmingApply = true
            }
        }
    }

    private var header: some View {
        HStack {
            Text("Dynamic voltage control (on the hub)")
                .font(.headline)
            Spacer()
            Button("Reload") {
                let target = hubSettings.adminTarget
                Task { await model.load(from: target) }
            }
            .disabled(model.loadState == .loading || model.applyState == .running)
        }
    }

    // MARK: Control

    private var applyButton: some View {
        let needsConfirming: Bool = model.applyPrompt?.warning != nil
        let label: String = needsConfirming || !model.hasChanges ? "Apply to hub" : applyLabel
        return Button(label) {
            confirmOrApply()
        }
        .buttonStyle(.borderedProminent)
        .disabled(!model.canApply)
    }

    private func exportMaySwitch(validated: Bool) -> Bool {
        let draft: HubControlSettings = model.draft
        return ExportRegulation.maySwitch(
            isOn: draft.dynamicExportEnabled,
            dynamicControl: draft.dynamicVoltageEnabled,
            validated: validated
        )
    }

    @ViewBuilder
    private var controlForm: some View {
        let validated = model.state?.exportControlValidated ?? false
        if let state = model.state {
            Text(
                state.setFromApp
                    ? "Settings saved from an app. They replace the control flags in the hub's configuration file."
                    : "Settings from the hub's configuration file. Applying saves them on the hub, where they take over from that file."
            )
            .font(.caption)
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
        }
        Toggle("Enable dynamic control", isOn: $model.draft.dynamicVoltageEnabled)
        Toggle("Enable import regulation", isOn: $model.draft.dynamicImportEnabled)
            .disabled(!model.draft.dynamicVoltageEnabled)
        // Turning export off is always allowed; turning it on needs the record.
        Toggle("Enable export regulation", isOn: $model.draft.dynamicExportEnabled)
            .disabled(!exportMaySwitch(validated: validated))
        Text(
            validated
                ? "Export register 43074 is validated for the hub's inverter."
                : "Export regulation needs this inverter's installation-validation record on the hub."
        )
        .font(.caption)
        .foregroundStyle(.secondary)
        limits
            .disabled(!model.draft.dynamicVoltageEnabled)
        DisclosureGroup("Advanced control behaviour", isExpanded: $model.showsAdvanced) {
            VStack(spacing: 8) {
                advancedSteps
                advancedTimes
            }
            .padding(.top, 6)
        }
        .disabled(!model.draft.dynamicVoltageEnabled)
        Toggle("Arbitrate priority with a Hypervolt charger", isOn: $model.draft.hypervoltEnabled)
            .disabled(!model.draft.dynamicVoltageEnabled)
        ChargeOrderForm(
            order: $model.draft.chargeOrder,
            saved: model.state?.settings.chargeOrder,
            entries: $model.entries
        )
        .disabled(!model.draft.dynamicVoltageEnabled || !model.draft.hypervoltEnabled)
        Toggle(
            "Hold the EV charger's voltage limits during Octopus charges",
            isOn: $model.draft.octopusEnabled
        )
        .disabled(!model.draft.dynamicVoltageEnabled)
        HStack(spacing: 8) {
            applyButton
            Button("Revert") {
                model.revert()
            }
            .disabled(!model.canRevert)
            if model.applyState == .running {
                ProgressView()
                    .controlSize(.small)
            }
        }
        FormProblem(text: model.changedElsewhere)
        FormProblem(text: model.problem)
        outcome(model.applyOutcome)
        Text("The hub checks every value with solis-poll's own rules before it changes anything.")
            .font(.caption)
            .foregroundStyle(.secondary)
    }

    // Apart from the form, which is already as much as the type checker should
    // be given at once.

    private var limits: some View {
        Group {
            limit("Minimum voltage", $model.draft.minimumVoltage, unit: "V")
            limit("Maximum voltage", $model.draft.maximumVoltage, unit: "V")
            limit("Maximum import", $model.draft.maximumImportKw, unit: "kW")
            limit("Import demand headroom", $model.draft.importHeadroomKw, unit: "kW")
            limit("Maximum export (inverter rating)", $model.draft.maximumExportKw, unit: "kW")
            limit("Export headroom above real export", $model.draft.exportHeadroomKw, unit: "kW")
            limit("Site export permission", $model.draft.siteExportPermissionKw, unit: "kW")
        }
    }

    private var advancedSteps: some View {
        Group {
            advanced("Safety margin", $model.draft.voltageSafetyMargin, unit: "V")
            advanced("Deadband", $model.draft.voltageDeadband, unit: "V")
            advanced("Increase step", $model.draft.increaseStepW)
            advanced("Reduction step", $model.draft.reductionStepW)
            advanced("Near-limit reduction", $model.draft.nearLimitReductionW)
            advanced("Emergency reduction", $model.draft.emergencyReductionW)
        }
    }

    private var advancedTimes: some View {
        Group {
            advanced("Settle time", $model.draft.controlSettleTime, unit: "s")
            advanced("Activation delay", $model.draft.controlActivationDelay, unit: "s")
            advanced("Deactivation delay", $model.draft.controlDeactivationDelay, unit: "s")
            advanced("Import activation", $model.draft.importActivationKw, unit: "kW")
            advanced("Export activation", $model.draft.exportActivationKw, unit: "kW")
            advanced("Minimum write interval", $model.draft.minimumWriteInterval, unit: "s")
        }
    }

    private func limit(_ label: String, _ value: Binding<Double>, unit: String) -> FigureRow {
        FigureRow(label, value, unit: unit, in: .limits, entries: $model.entries)
    }

    private func advanced(_ label: String, _ value: Binding<Double>, unit: String) -> FigureRow {
        FigureRow(label, value, unit: unit, in: .advanced, entries: $model.entries)
    }

    /// The steps, which are all in whole watts.
    private func advanced(_ label: String, _ value: Binding<Int>) -> FigureRow {
        FigureRow(label, value, unit: "W", in: .advanced, entries: $model.entries)
    }

    // MARK: Sign-in

    @ViewBuilder
    private var hypervoltSection: some View {
        Text("Hypervolt on the hub")
            .font(.headline)
        if let account = model.state?.hypervolt, account.signedIn {
            Label(
                "Signed in\(account.chargerId.map { ": charger \($0)" } ?? "")",
                systemImage: "checkmark.circle"
            )
            .font(.caption)
            .foregroundStyle(.green)
        } else {
            Label("The hub is not signed in to Hypervolt", systemImage: "person.crop.circle.badge.questionmark")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        TextField("Hypervolt account email", text: $model.hypervoltEmail)
            .textFieldStyle(.roundedBorder)
            .disableAutocorrection(true)
        SecureField("Hypervolt account password", text: $model.hypervoltPassword)
            .textFieldStyle(.roundedBorder)
        HStack(spacing: 8) {
            Button("Sign in on the hub") {
                let target = hubSettings.adminTarget
                Task { await model.signInToHypervolt(for: target) }
            }
            .disabled(
                model.hypervoltEmail.trimmingCharacters(in: .whitespaces).isEmpty
                    || model.hypervoltPassword.isEmpty || model.hypervoltState == .running
            )
            if model.hypervoltState == .running {
                ProgressView()
                    .controlSize(.small)
            }
        }
        outcome(model.hypervoltState)
        Text(
            "The password goes to the hub once, which hands it to hypervolt-login there. Only the "
                + "refresh token it gets back is stored on the hub; the password is kept nowhere."
                + transportNote
        )
        .font(.caption)
        .foregroundStyle(.secondary)
        .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder
    private var octopusSection: some View {
        Text("Intelligent Octopus on the hub")
            .font(.headline)
        if let account = model.state?.octopus, account.signedIn {
            Label(
                "Signed in\(account.accountNumber.map { ": account \($0)" } ?? "")",
                systemImage: "checkmark.circle"
            )
            .font(.caption)
            .foregroundStyle(.green)
        } else {
            Label("The hub is not signed in to Octopus", systemImage: "person.crop.circle.badge.questionmark")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        SecureField("Octopus API key (sk_live_…)", text: $model.octopusAPIKey)
            .textFieldStyle(.roundedBorder)
        HStack(spacing: 8) {
            TextField("Account number (optional)", text: $model.octopusAccount)
                .textFieldStyle(.roundedBorder)
                .disableAutocorrection(true)
            TextField("Device ID (optional)", text: $model.octopusDevice)
                .textFieldStyle(.roundedBorder)
                .disableAutocorrection(true)
        }
        HStack(spacing: 8) {
            Button("Sign in on the hub") {
                let target = hubSettings.adminTarget
                Task { await model.signInToOctopus(for: target) }
            }
            .disabled(
                model.octopusAPIKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || model.octopusState == .running
            )
            if model.octopusState == .running {
                ProgressView()
                    .controlSize(.small)
            }
            Spacer()
            if let apiAccess = URL(
                string: "https://octopus.energy/dashboard/new/accounts/personal-details/api-access"
            ) {
                Link("Find your API key", destination: apiAccess)
                    .font(.caption)
            }
        }
        outcome(model.octopusState)
        Text(
            "The key goes to the hub once, which hands it to octopus-login there to check with "
                + "Octopus and save at owner-only permissions. This app never stores it."
                + transportNote
        )
        .font(.caption)
        .foregroundStyle(.secondary)
        .fixedSize(horizontal: false, vertical: true)
    }

    /// Over the LAN address, as with the token, a secret travels unencrypted.
    private var transportNote: String {
        model.endpointLabel == HubEndpointKind.lan.label
            ? " On the LAN address it travels unencrypted, like the hub token."
            : ""
    }

    // MARK: Pieces

    @ViewBuilder
    private func outcome(_ state: HubControlModel.ActionState) -> some View {
        switch state {
        case .idle, .running:
            EmptyView()
        case let .succeeded(message):
            Label(message, systemImage: "checkmark.circle")
                .font(.caption)
                .foregroundStyle(.green)
                .fixedSize(horizontal: false, vertical: true)
        case let .failed(message):
            Label(message, systemImage: "exclamationmark.triangle")
                .font(.caption)
                .foregroundStyle(.orange)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}
