import AppKit
import SwiftUI

/// What happened, or would happen, in one destination.
struct MigrationOutcome: Identifiable {
    let harness: String
    var results: [ImportResultDTO] = []
    var error: String?
    /// Written to a path the user gave, so the harness itself doesn't have it.
    var isCustomLocation = false

    var id: String { harness }
    var moved: Int { results.filter { ["dry_run", "imported", "overwritten", "bundled"].contains($0.status) }.count }
    var skipped: Int { results.filter { $0.status == "skipped_existing" }.count }
    var failed: Int { error != nil ? 1 : results.count - moved - skipped }
}

@MainActor
final class MigrateSheetState: ObservableObject {
    @Published var targets: Set<String> = []
    @Published var overwrite: Bool = false
    @Published var maxMessages: Int = 200
    @Published var includeTools: Bool = false
    @Published var includeReasoning: Bool = false
    @Published var agyMode: String = "local"
    @Published var agyModel: String = "Gemini 3.8 Flash"
    @Published var t3Provider: String = ""
    @Published var targetPathOverride: String = ""
    @Published var showAdvanced: Bool = false
    /// Harnesses whose desktop app is open, with the app's name.
    @Published var openApps: [String: String] = [:]

    /// Destinations of the run in progress, in order. Empty when idle.
    @Published var running: [String] = []
    /// How many of `running` have finished.
    @Published var finished: Int = 0
    /// Whether the run in progress is a preview.
    @Published var runIsPreview: Bool = true
    @Published var outcomes: [MigrationOutcome] = []
    /// Whether `outcomes` came from a preview or a real migration.
    @Published var resultIsPreview: Bool = true
    @Published var errorMsg: String?

    var isRunning: Bool { !running.isEmpty }

    /// Apps that hold their own store open, by harness.
    private static let apps = [
        "antigravity": (name: "Antigravity", bundle: "antigravity"),
        "t3": (name: "T3 Code", bundle: "t3"),
        "opencode": (name: "OpenCode", bundle: "opencode"),
    ]

    private func runningApps(for harness: String) -> [NSRunningApplication] {
        guard let app = Self.apps[harness] else { return [] }
        return NSWorkspace.shared.runningApplications.filter {
            !$0.isTerminated
                && (($0.localizedName ?? "").localizedCaseInsensitiveContains(app.name)
                    || ($0.bundleIdentifier ?? "").localizedCaseInsensitiveContains(app.bundle))
        }
    }

    func refreshOpenApps() {
        var next: [String: String] = [:]
        for (harness, app) in Self.apps {
            if let found = runningApps(for: harness).first { next[harness] = found.localizedName ?? app.name }
        }
        if next != openApps { openApps = next }
    }

    /// The open app that would clash with writing to this harness, if any.
    func conflict(for harness: String) -> String? {
        if harness == "antigravity" && agyMode != "local" { return nil }
        return openApps[harness]
    }

    func quitApps(for harnesses: [String]) {
        for harness in harnesses { runningApps(for: harness).forEach { $0.terminate() } }
        for delay in [0.9, 1.8] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in self?.refreshOpenApps() }
        }
    }

    func openOpenCodeApp() {
        let appURL = URL(fileURLWithPath: "/Applications/OpenCode.app")
        if FileManager.default.fileExists(atPath: appURL.path) {
            NSWorkspace.shared.openApplication(at: appURL, configuration: NSWorkspace.OpenConfiguration())
        }
    }
}

struct MigrateSheet: View {
    @ObservedObject var vm: BridgeViewModel
    let onClose: () -> Void

    @StateObject private var state = MigrateSheetState()
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Local private var draw = 0.0
    @Local private var lit = 0.0

    private static let allTargets = ["t3", "antigravity", "codex", "claude", "cursor", "opencode"]

    private var count: Int { vm.targetSessionsCount }
    private var noun: String { count == 1 ? "session" : "sessions" }

    private var sources: [String] {
        var seen: [String] = []
        for s in vm.targetSessionsForAction where !seen.contains(s.harness) { seen.append(s.harness) }
        return seen
    }

    private var isFromExports: Bool {
        if case .exportedFolder = vm.selection { return true }
        return false
    }

    /// Everywhere these sessions could go. The harness they all came from isn't a destination,
    /// except for an exported folder, which can be restored to where it was made.
    private var targets: [String] {
        guard !isFromExports, sources.count == 1 else { return Self.allTargets }
        return Self.allTargets.filter { $0 != sources[0] }
    }

    private var chosen: [String] { targets.filter(state.targets.contains) }

    private var customPath: String { state.targetPathOverride.trimmingCharacters(in: .whitespacesAndNewlines) }
    /// One path can't serve several destinations, so it only counts when there is one.
    private var usesCustomLocation: Bool { chosen.count == 1 && !customPath.isEmpty }

    private var isDone: Bool { !state.outcomes.isEmpty && !state.resultIsPreview }
    private var movedCount: Int { state.outcomes.reduce(0) { $0 + $1.moved } }
    private var skippedCount: Int { state.outcomes.reduce(0) { $0 + $1.skipped } }
    /// Destinations that received, or would receive, something.
    private var reached: [MigrationOutcome] { state.outcomes.filter { $0.moved > 0 } }

    /// Destinations still open to these sessions once a migration has finished.
    private var remaining: [String] {
        targets.filter { id in !state.outcomes.contains { $0.harness == id && $0.error == nil && !$0.isCustomLocation } }
    }

    private static func shortName(_ harness: String) -> String {
        harness == "cursor" ? "Grok / Cursor" : HarnessInfo.displayName(for: harness)
    }

    private static func names(_ harnesses: [String]) -> String {
        harnesses.count > 3 ? "\(harnesses.count) harnesses" : list(harnesses.map(shortName))
    }

    private static func list(_ items: [String]) -> String {
        guard items.count > 1 else { return items.first ?? "" }
        return items.dropLast().joined(separator: ", ") + " and " + items[items.count - 1]
    }

    var body: some View {
        VStack(spacing: 0) {
            scene
            VStack(alignment: .leading, spacing: 0) {
                if !state.outcomes.isEmpty {
                    results.transition(.arrive)
                } else {
                    setup.transition(.arrive)
                }
                if let error = state.errorMsg {
                    Text(error)
                        .font(SBFont.small)
                        .foregroundStyle(SBTheme.failure)
                        .textSelection(.enabled)
                        .lineLimit(6)
                        .padding(.top, 12)
                }
                footer
                    .id("\(state.isRunning) \(isDone) \(state.outcomes.isEmpty)")
                    .transition(.arrive)
                    .padding(.top, 20)
            }
            .padding(.horizontal, 24)
            .padding(.top, 20)
            .padding(.bottom, 20)
        }
        .frame(width: 700)
        .background(SBTheme.canvas)
        .onAppear {
            if state.targets.isEmpty, let first = targets.first { state.targets = [first] }
            state.refreshOpenApps()
            if reduceMotion {
                draw = 1
            } else {
                withAnimation(.easeInOut(duration: 1.0).delay(0.15)) { draw = 1 }
            }
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didLaunchApplicationNotification)) { _ in state.refreshOpenApps() }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didTerminateApplicationNotification)) { _ in state.refreshOpenApps() }
    }

    // MARK: Scene

    /// The far shore: where the sessions are going, or where they have landed.
    private var farShore: [String] {
        if state.isRunning { return state.running }
        if !state.outcomes.isEmpty { return reached.map(\.harness) }
        return chosen
    }

    private var currentTarget: String? {
        state.finished < state.running.count ? state.running[state.finished] : nil
    }

    private var scene: some View {
        CrossingScene(
            draw: draw,
            lit: lit,
            lampColor: HarnessInfo.accentColor(for: currentTarget ?? farShore.last ?? ""),
            isPreview: state.isRunning ? state.runIsPreview : state.resultIsPreview,
            parcels: state.isRunning ? max(1, count) : 0,
            parcelColor: HarnessInfo.accentColor(for: sources.first ?? "")
        )
        .frame(height: 236)
        .overlay(alignment: .bottomLeading) {
            HStack(spacing: -8) {
                ForEach(Array(sources.prefix(3)), id: \.self) { ShoreMark(harness: $0) }
            }
            .padding(.leading, 18)
            .padding(.bottom, 26)
        }
        .overlay(alignment: .bottomTrailing) {
            HStack(spacing: farShore.count > 5 ? -17 : (farShore.count > 3 ? -12 : -8)) {
                ForEach(farShore, id: \.self) { id in
                    let landed = isLanded(id)
                    ShoreMark(harness: id, landed: landed, waiting: state.isRunning && !state.runIsPreview && !landed && id != currentTarget)
                        .zIndex(id == currentTarget ? 1 : 0)
                        .transition(reduceMotion ? .opacity : .scale(scale: 0.6).combined(with: .opacity))
                }
            }
            .animation(SBMotion.move, value: farShore)
            .animation(SBMotion.move, value: state.finished)
            .padding(.trailing, 18)
            .padding(.bottom, 26)
        }
        .clipped()
        .accessibilityElement()
        .accessibilityLabel("From \(Self.list(sources.map(Self.shortName))) to \(Self.list(farShore.map(Self.shortName)))")
    }

    /// Only a real migration lands anything.
    private func isLanded(_ id: String) -> Bool {
        if state.isRunning {
            return !state.runIsPreview && state.running.prefix(state.finished).contains(id)
        }
        return isDone
    }

    // MARK: Setup

    private var headline: String {
        let places = Self.names(reached.map(\.harness))
        if isDone {
            guard let first = reached.first else { return "Nothing was migrated" }
            guard reached.allSatisfy({ $0.moved == first.moved }) else { return "Migrated to \(places)" }
            let place = reached.count == 1 && first.isCustomLocation ? "your custom location" : places
            return "\(first.moved) \(first.moved == 1 ? "session is" : "sessions are") now in \(place)"
        }
        if !state.outcomes.isEmpty {
            if reached.isEmpty { return "Nothing to migrate" }
            return state.outcomes.count == 1 ? "Ready to migrate \(movedCount) of \(count)" : "Ready to migrate to \(places)"
        }
        return chosen.isEmpty ? "Migrate \(count) \(noun)" : "Migrate \(count) \(noun) to \(Self.names(chosen))"
    }

    private var title: some View {
        Text(headline)
            .font(SBFont.title)
            .foregroundStyle(SBTheme.ink)
            // Swap whole, so a changed headline never shows through the old one.
            .id(headline)
            .transition(.arrive)
            .accessibilityAddTraits(.isHeader)
    }

    private var setup: some View {
        VStack(alignment: .leading, spacing: 0) {
            title
            Text("Copies the conversation so you can carry on there. The original stays where it is.")
                .font(SBFont.label)
                .foregroundStyle(SBTheme.inkSecondary)
                .padding(.top, 5)

            HStack {
                Text("Pick one or more destinations")
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.inkTertiary)
                Spacer()
                Button(chosen.count == targets.count ? "Clear" : "Select all") {
                    withAnimation(SBMotion.move) {
                        state.targets = chosen.count == targets.count ? [] : Set(targets)
                    }
                }
                .buttonStyle(SBButtonStyle(kind: .quiet))
                .padding(.trailing, -11)
            }
            .padding(.top, 12)

            targetPicker.padding(.top, 4)

            if !conflicts(chosen).isEmpty, !usesCustomLocation {
                runningWarning(conflicts(chosen))
                    .padding(.top, 12)
                    .transition(.opacity)
            }

            VStack(alignment: .leading, spacing: 8) {
                if chosen.contains("t3") {
                    SettingRow(title: "Provider in T3 Code") {
                        SlidingSegments(options: [
                            ("", "Automatic"), ("codex", "Codex"), ("claudeAgent", "Claude"), ("antigravity", "Antigravity"),
                        ], selection: $state.t3Provider)
                        .frame(width: 380)
                    }
                }
                if chosen.contains("antigravity") {
                    SettingRow(title: "Where in Antigravity") {
                        SlidingSegments(options: [
                            ("local", "Desktop"), ("cli", "CLI"), ("bundle", "Bundle"), ("api", "API"),
                        ], selection: $state.agyMode)
                        .frame(width: 380)
                    }
                    if state.agyMode == "cli" || state.agyMode == "api" {
                        SettingRow(title: "Model in Antigravity") {
                            TextField("Gemini 3.8 Flash", text: $state.agyModel)
                                .textFieldStyle(.roundedBorder)
                                .frame(width: 250)
                            Menu("Presets") {
                                ForEach(["Gemini 3.8 Flash", "Gemini Hydrogen"], id: \.self) { preset in
                                    Button(preset) { state.agyModel = preset }
                                }
                            }
                            .fixedSize()
                        }
                    }
                }
                SettingRow(title: "Messages per session") {
                    Picker("Messages per session", selection: $state.maxMessages) {
                        Text("Up to 50").tag(50)
                        Text("Up to 200").tag(200)
                        Text("Up to 500").tag(500)
                        Text("No limit").tag(0)
                    }
                    .labelsHidden()
                    .fixedSize()
                }
                SettingRow(title: "Also include") {
                    HStack(spacing: 18) {
                        Toggle("Tool calls", isOn: $state.includeTools)
                        Toggle("Reasoning", isOn: $state.includeReasoning)
                    }
                    .toggleStyle(.checkbox)
                    .tint(SBTheme.accent)
                }
                SettingRow(title: "If it's already there") {
                    SlidingSegments(options: [(false, "Skip it"), (true, "Replace it")], selection: $state.overwrite)
                        .frame(width: 200)
                }
                if chosen.count > 1 {
                    EmptyView()
                } else if state.showAdvanced {
                    SettingRow(title: "Custom location") {
                        TextField("Database file or folder", text: $state.targetPathOverride)
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 380)
                    }
                    .transition(.opacity)
                } else {
                    Button("Use a custom location…") {
                        withAnimation(SBMotion.swap) { state.showAdvanced = true }
                    }
                    .buttonStyle(SBButtonStyle(kind: .quiet))
                    .padding(.leading, -11)
                }
            }
            .font(SBFont.label)
            .padding(.top, 16)
        }
        .disabled(state.isRunning)
    }

    private var targetPicker: some View {
        HStack(spacing: 6) {
            ForEach(targets, id: \.self) { id in
                let selected = state.targets.contains(id)
                let color = HarnessInfo.accentColor(for: id)
                Button {
                    withAnimation(SBMotion.move) {
                        if selected { state.targets.remove(id) } else { state.targets.insert(id) }
                    }
                } label: {
                    VStack(spacing: 7) {
                        HarnessGlyph(harness: id, size: 30, filled: selected)
                        Text(Self.shortName(id))
                            .font(.system(size: 12, weight: selected ? .semibold : .regular))
                            .foregroundStyle(selected ? SBTheme.ink : SBTheme.inkSecondary)
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: 74)
                    .background {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(selected ? SBTheme.wash : .clear)
                            .overlay {
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .strokeBorder(selected ? color : SBTheme.hairline, lineWidth: selected ? 1.5 : 1)
                            }
                    }
                    .overlay(alignment: .topTrailing) {
                        Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                            .font(.system(size: 13))
                            .foregroundStyle(selected ? color : SBTheme.inkTertiary.opacity(0.6))
                            .contentTransition(.symbolEffect(.replace))
                            .padding(7)
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(Self.shortName(id))
                .accessibilityAddTraits(selected ? .isSelected : [])
            }
        }
    }

    /// Of these destinations, the ones whose app is open and would clash.
    private func conflicts(_ harnesses: [String]) -> [String] {
        harnesses.filter { state.conflict(for: $0) != nil }
    }

    private func runningWarning(_ harnesses: [String]) -> some View {
        let apps = harnesses.compactMap(state.conflict)
        let one = apps.count == 1
        return HStack(spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(SBTheme.warning)
            Text("\(Self.list(apps)) \(one ? "is" : "are") open. Quit \(one ? "it" : "them") first, or the new sessions may be overwritten when \(one ? "it closes" : "they close").")
                .font(SBFont.label)
                .foregroundStyle(SBTheme.ink)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            Button(one ? "Quit \(apps[0])" : "Quit all \(apps.count)") { state.quitApps(for: harnesses) }
                .buttonStyle(SBButtonStyle())
        }
        .padding(.leading, 12)
        .padding(.trailing, 8)
        .padding(.vertical, 8)
        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.warning.opacity(0.13)))
    }

    // MARK: Results

    /// With several destinations, one session reads best as a row per harness; more need a heading each.
    private var groupsResults: Bool { state.outcomes.count > 1 && count > 1 }

    private var resultsHeight: CGFloat {
        let rows = state.outcomes.reduce(0) { $0 + max(1, $1.results.count) }
        return CGFloat(rows) * 51 + (groupsResults ? CGFloat(state.outcomes.count) * 36 : 0)
    }

    private var results: some View {
        VStack(alignment: .leading, spacing: 0) {
            title
            Text(resultMessage)
                .font(SBFont.label)
                .foregroundStyle(SBTheme.inkSecondary)
                .fixedSize(horizontal: false, vertical: true)
                .id(resultMessage)
                .transition(.arrive)
                .padding(.top, 5)
                .padding(.bottom, 14)

            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(state.outcomes) { outcome in
                        if groupsResults {
                            HStack(spacing: 8) {
                                HarnessGlyph(harness: outcome.harness, size: 20)
                                Text(Self.shortName(outcome.harness)).font(SBFont.heading).foregroundStyle(SBTheme.ink)
                            }
                            .frame(height: 36, alignment: .leading)
                        }
                        let badge = state.outcomes.count > 1 && !groupsResults ? outcome.harness : nil
                        if let error = outcome.error {
                            ResultRow(title: Self.shortName(outcome.harness), status: "error", detail: error, isError: true, harness: badge)
                            divider
                        }
                        ForEach(outcome.results) { result in
                            ResultRow(
                                title: badge.map(Self.shortName) ?? result.title,
                                status: result.status,
                                detail: result.error ?? result.detail,
                                isError: result.error != nil,
                                messages: result.message_count,
                                harness: badge
                            )
                            divider
                        }
                    }
                }
            }
            .frame(height: min(isDone && remaining.isEmpty ? 310 : (isDone ? 214 : 260), resultsHeight))

            let clashing = conflicts(reached.map(\.harness))
            if state.resultIsPreview, !clashing.isEmpty, !usesCustomLocation {
                runningWarning(clashing).padding(.top, 14)
            }
            if isDone, !remaining.isEmpty {
                onward.padding(.top, 18)
            }
        }
    }

    private var divider: some View { Rectangle().fill(SBTheme.hairline).frame(height: 1) }

    /// One click carries the same sessions to the next harness, without leaving the finished screen.
    private var onward: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("Send \(count == 1 ? "it" : "them") somewhere else too")
                    .font(SBFont.heading)
                    .foregroundStyle(SBTheme.ink)
                Spacer()
                if remaining.count > 1 {
                    Button("Send to all \(remaining.count)") { sendOn(to: remaining) }
                        .buttonStyle(SBButtonStyle(kind: .quiet))
                        .padding(.trailing, -11)
                }
            }
            .frame(height: 26)
            HStack(spacing: 6) {
                ForEach(remaining, id: \.self) { id in
                    OnwardButton(harness: id, name: Self.shortName(id), openApp: state.conflict(for: id)) { sendOn(to: [id]) }
                        .transition(.opacity)
                }
            }
        }
        .disabled(state.isRunning)
        .opacity(state.isRunning ? 0.5 : 1)
    }

    private var resultMessage: String {
        let failed = state.outcomes.reduce(0) { $0 + $1.failed }
        let single = state.outcomes.count == 1 ? state.outcomes[0] : nil
        var parts: [String] = []
        if state.resultIsPreview { parts.append("This was a preview, so nothing has been written yet.") }
        if skippedCount > 0 {
            let one = skippedCount == 1
            let verb = state.resultIsPreview ? "will be" : (one ? "was" : "were")
            if let single {
                parts.append("\(skippedCount) \(one ? "is" : "are") already in \(Self.shortName(single.harness)) and \(verb) skipped.")
            } else {
                parts.append("\(skippedCount) \(one ? "copy was" : "copies were") already there and \(verb) skipped.")
            }
        }
        let native = isFromExports ? [] : state.outcomes.compactMap { outcome -> String? in
            let n = vm.targetSessionsForAction.filter { $0.harness == outcome.harness }.count
            return n > 0 ? "\(n) from \(Self.shortName(outcome.harness))" : nil
        }
        if !native.isEmpty { parts.append("Sessions aren't copied into the harness they came from (\(Self.list(native))).") }
        if failed > 0 { parts.append(state.resultIsPreview ? "\(failed) can't be migrated." : "\(failed) couldn't be migrated.") }
        if parts.isEmpty {
            if let single {
                parts.append(single.isCustomLocation ? "The files are listed below." : "Open \(Self.shortName(single.harness)) to pick up where you left off.")
            } else {
                parts.append("Open any of them to pick up where you left off.")
            }
        }
        return parts.joined(separator: " ")
    }

    // MARK: Footer

    private var footer: some View {
        HStack(spacing: 8) {
            if state.isRunning {
                Text(progressText)
                    .font(SBFont.label)
                    .foregroundStyle(SBTheme.inkSecondary)
                Spacer()
            } else if isDone {
                if reached.contains(where: { $0.harness == "opencode" && !$0.isCustomLocation }),
                   FileManager.default.fileExists(atPath: "/Applications/OpenCode.app") {
                    Button(state.openApps["opencode"] != nil ? "Relaunch OpenCode" : "Open OpenCode") { openOpenCode() }
                        .buttonStyle(SBButtonStyle(large: true))
                }
                if !remaining.isEmpty {
                    Button("Change options") { chooseAgain(remaining.prefix(1)) }
                        .buttonStyle(SBButtonStyle(kind: .quiet, large: true))
                        .padding(.leading, reached.contains { $0.harness == "opencode" } ? 0 : -16)
                }
                Spacer()
                Button("Done") { onClose() }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))
            } else if !state.outcomes.isEmpty {
                Button("Change options") { reset() }
                    .buttonStyle(SBButtonStyle(kind: .quiet, large: true))
                    .padding(.leading, -16)
                Spacer()
                Button("Cancel") { onClose() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))
                if movedCount > 0 {
                    Button(state.outcomes.count == 1 ? "Migrate \(movedCount) \(movedCount == 1 ? "session" : "sessions")" : "Migrate to \(reached.count) \(reached.count == 1 ? "harness" : "harnesses")") {
                        run(reached.map(\.harness), preview: false)
                    }
                        .keyboardShortcut(.defaultAction)
                        .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                } else if skippedCount > 0 {
                    Button("Preview replacing \(skippedCount == 1 ? "it" : "them")") {
                        state.overwrite = true
                        run(chosen, preview: true)
                    }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                }
            } else {
                Button("Migrate without preview") { run(chosen, preview: false) }
                    .buttonStyle(SBButtonStyle(kind: .quiet, large: true))
                    .padding(.leading, -16)
                    .disabled(count == 0 || chosen.isEmpty)
                Spacer()
                Button("Cancel") { onClose() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))
                Button("Preview") { run(chosen, preview: true) }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                    .disabled(count == 0 || chosen.isEmpty)
            }
        }
        .frame(height: 32)
    }

    // MARK: Actions

    private var progressText: String {
        if state.runIsPreview { return "Checking what would change…" }
        let name = Self.shortName(currentTarget ?? state.running.last ?? "")
        return state.running.count == 1
            ? "Migrating to \(name)…"
            : "Migrating to \(name), \(min(state.finished + 1, state.running.count)) of \(state.running.count)…"
    }

    private func reset() {
        withAnimation(SBMotion.swap) {
            state.outcomes = []
            state.resultIsPreview = true
            state.errorMsg = nil
            lit = 0
        }
    }

    /// Back to the options with these destinations picked.
    private func chooseAgain(_ harnesses: some Sequence<String>) {
        state.targets = Set(harnesses)
        state.targetPathOverride = ""
        state.overwrite = false
        reset()
    }

    private func sendOn(to harnesses: [String]) {
        // An open app needs dealing with first, and the options screen has the button for it.
        guard conflicts(harnesses).isEmpty else { return chooseAgain(harnesses) }
        // One click should only ever add, whatever was chosen for the first destination.
        state.overwrite = false
        run(harnesses, preview: false, addingToResults: true)
    }

    private func openOpenCode() {
        if state.openApps["opencode"] != nil {
            state.quitApps(for: ["opencode"])
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.4) { state.openOpenCodeApp() }
        } else {
            state.openOpenCodeApp()
        }
    }

    private func run(_ harnesses: [String], preview: Bool, addingToResults: Bool = false) {
        guard !harnesses.isEmpty, !state.isRunning else { return }
        let path = !addingToResults && usesCustomLocation ? customPath : nil
        state.runIsPreview = preview
        state.finished = 0
        state.running = harnesses
        state.errorMsg = nil
        withAnimation(SBMotion.swap) { lit = 0 }

        Task {
            var done: [MigrationOutcome] = []
            if preview {
                // Previews only read, so they can all look at once.
                let checks = harnesses.map { id in Task { await migrate(to: id, preview: true, path: path) } }
                for check in checks { done.append(await check.value) }
            } else {
                // One at a time: each crossing lights its share of the bridge.
                for (i, id) in harnesses.enumerated() {
                    done.append(await migrate(to: id, preview: false, path: path))
                    state.finished = i + 1
                    if i + 1 < harnesses.count, done.contains(where: { $0.moved > 0 }) {
                        withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.8)) { lit = Double(i + 1) / Double(harnesses.count) }
                    }
                }
            }

            state.refreshOpenApps()
            if done.count == 1, let error = done[0].error {
                // Stay where we were, with the reason.
                withAnimation(SBMotion.swap) { state.running = [] }
                state.errorMsg = error
                return
            }
            withAnimation(SBMotion.swap) {
                state.outcomes = addingToResults
                    ? state.outcomes.filter { old in !harnesses.contains(old.harness) } + done
                    : done
                state.resultIsPreview = preview
                state.running = []
            }
            if done.contains(where: { $0.moved > 0 }) {
                withAnimation(reduceMotion ? nil : .easeInOut(duration: 1.3)) { lit = 1 }
            }
            if !preview { await vm.reloadAfterImport() }
        }
    }

    private func migrate(to harness: String, preview: Bool, path: String?) async -> MigrationOutcome {
        var outcome = MigrationOutcome(harness: harness, isCustomLocation: path != nil)
        let usesModel = harness == "antigravity" && (state.agyMode == "cli" || state.agyMode == "api")
        do {
            for batch in batches(for: harness) {
                let response = try await BridgeRunner.shared.importSessions(
                    selection: batch.source,
                    sessionIds: batch.ids,
                    toHarness: harness,
                    dryRun: preview,
                    overwrite: state.overwrite,
                    maxMessages: state.maxMessages,
                    includeTools: state.includeTools,
                    includeReasoning: state.includeReasoning,
                    agyMode: state.agyMode,
                    model: usesModel ? state.agyModel : nil,
                    t3Provider: state.t3Provider.isEmpty ? nil : state.t3Provider,
                    targetPath: path
                )
                outcome.results += response.results
            }
        } catch {
            outcome.error = error.localizedDescription
        }
        return outcome
    }

    /// The sessions to send to a harness, one batch per harness they come from. A copy can keep its
    /// original's ID, so asking each source only for its own IDs stops a copy made a moment ago from
    /// being picked up as another original. Sessions that already live in the destination are left out.
    private func batches(for harness: String) -> [(source: SidebarSelection, ids: [String])] {
        if isFromExports { return [(vm.selection, vm.targetSessionIDsForAction)] }
        return sources.filter { $0 != harness }.map { source in
            (.harness(source), vm.targetSessionsForAction.filter { $0.harness == source }.map(\.session_id))
        }
    }
}

/// Which agent stands on this side of the water.
private struct ShoreMark: View {
    let harness: String
    var landed = false
    var waiting = false

    var body: some View {
        RoundedRectangle(cornerRadius: 13, style: .continuous)
            .fill(SBTheme.canvas)
            .frame(width: 46, height: 46)
            .overlay { HarnessGlyph(harness: harness, size: 36).opacity(waiting ? 0.4 : 1) }
            .overlay(alignment: .topLeading) { // the next mark covers the trailing edge
                if landed {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 15, weight: .semibold))
                        .symbolRenderingMode(.palette)
                        .foregroundStyle(SBTheme.canvas, SBTheme.success)
                        .background(Circle().fill(SBTheme.canvas).padding(-1.5))
                        .offset(x: -3, y: -5)
                        .transition(.scale(scale: 0.4).combined(with: .opacity))
                }
            }
            .shadow(color: .black.opacity(0.28), radius: 5, y: 3)
    }
}

private struct OnwardButton: View {
    let harness: String
    let name: String
    let openApp: String?
    let action: () -> Void

    @Local private var hovering = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 7) {
                HarnessGlyph(harness: harness, size: 22, filled: hovering)
                Text(name)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(SBTheme.ink)
                    .lineLimit(1)
                    .minimumScaleFactor(0.85)
            }
            .padding(.horizontal, 6)
            .frame(maxWidth: .infinity)
            .frame(height: 40)
            .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(hovering ? SBTheme.washStrong : SBTheme.wash))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { over in withAnimation(SBMotion.quick) { hovering = over } }
        .help(openApp.map { "\($0) is open, so you'll be asked to quit it first" } ?? "Migrate to \(name) now with the same options")
        .accessibilityLabel("Migrate to \(name)")
    }
}

private struct ResultRow: View {
    let title: String
    let status: String
    let detail: String
    let isError: Bool
    var messages: Int?
    /// Shown when rows stand for destinations rather than sessions.
    var harness: String?

    private var outcome: (text: String, icon: String, color: Color) {
        switch status {
        case "imported": return ("Migrated", "checkmark", SBTheme.success)
        case "overwritten": return ("Replaced", "checkmark", SBTheme.success)
        case "bundled": return ("Bundled", "checkmark", SBTheme.success)
        case "dry_run": return ("Will migrate", "arrow.right", SBTheme.accentText)
        case "skipped_existing": return ("Already there", "minus", SBTheme.inkSecondary)
        default: return ("Failed", "xmark", SBTheme.failure)
        }
    }

    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: outcome.icon)
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(outcome.color)
                .frame(width: 14)
            if let harness { HarnessGlyph(harness: harness, size: 26) }
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(SBTheme.ink)
                    .lineLimit(1)
                Text(detail)
                    .font(SBFont.small)
                    .foregroundStyle(isError ? SBTheme.failure : SBTheme.inkTertiary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(detail)
            }
            Spacer(minLength: 8)
            if let messages {
                Text("\(messages) \(messages == 1 ? "message" : "messages")")
                    .font(SBFont.small.monospacedDigit())
                    .foregroundStyle(SBTheme.inkTertiary)
            }
            Text(outcome.text)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(outcome.color)
                .frame(width: 88, alignment: .trailing)
        }
        .frame(height: 50)
    }
}
