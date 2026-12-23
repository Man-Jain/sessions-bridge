import AppKit
import SwiftUI

@MainActor
final class ExportSheetState: ObservableObject {
    @Published var format: String = "both"
    @Published var outputDir: URL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Documents/ExportedSessions")
    @Published var includeTools: Bool = false
    @Published var includeReasoning: Bool = false
    @Published var includeDeveloper: Bool = false
    @Published var isRunning: Bool = false
    @Published var exportResult: ExportResponse?
    @Published var errorMsg: String?
}

struct ExportSheet: View {
    @ObservedObject var vm: BridgeViewModel
    let onClose: () -> Void

    @StateObject private var state = ExportSheetState()

    private let formatOptions: [(id: String, title: String, subtitle: String)] = [
        ("both", "MD + TXT", ".md & .txt"),
        ("md", "Markdown", ".md"),
        ("txt", "Plaintext", ".txt"),
        ("json", "JSON", ".json"),
        ("all", "All Formats", ".md, .txt, .json"),
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            // Header
            HStack(alignment: .center) {
                HStack(spacing: 10) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(SBTheme.brandGradient)
                            .frame(width: 34, height: 34)
                        Image(systemName: "square.and.arrow.up")
                            .font(.system(size: 15, weight: .semibold))
                            .foregroundStyle(.white)
                    }
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Export Transcripts")
                            .font(.system(size: 16, weight: .bold))
                            .tracking(-0.2)
                        Text("\(vm.targetSessionsCount) session(s) ready to archive")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Button { onClose() } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11, weight: .bold))
                        .foregroundStyle(.secondary)
                        .frame(width: 26, height: 26)
                        .background(Circle().fill(SBTheme.subtleFill))
                }
                .buttonStyle(.plain)
            }

            // Format Selector
            VStack(alignment: .leading, spacing: 8) {
                SheetSectionLabel(title: "OUTPUT FORMAT")
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 94), spacing: 8)], spacing: 8) {
                    ForEach(formatOptions, id: \.id) { opt in
                        let selected = state.format == opt.id
                        Button {
                            withAnimation(.easeOut(duration: 0.14)) {
                                state.format = opt.id
                            }
                        } label: {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(opt.title)
                                    .font(.system(size: 12, weight: .semibold))
                                    .foregroundStyle(selected ? .white : .primary)
                                    .lineLimit(1)
                                Text(opt.subtitle)
                                    .font(.system(size: 10, design: .monospaced))
                                    .foregroundStyle(selected ? Color.white.opacity(0.85) : .secondary)
                                    .lineLimit(1)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 9)
                            .background(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .fill(selected ? AnyShapeStyle(SBTheme.brandGradient) : AnyShapeStyle(SBTheme.cardSurface))
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .strokeBorder(selected ? Color.clear : SBTheme.hairline, lineWidth: 0.75)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            .padding(14)
            .background(RoundedRectangle(cornerRadius: 13, style: .continuous).fill(SBTheme.subtleFill))
            .overlay(RoundedRectangle(cornerRadius: 13, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.75))

            // Folder
            VStack(alignment: .leading, spacing: 8) {
                SheetSectionLabel(title: "DESTINATION")
                HStack(spacing: 10) {
                    Image(systemName: "folder.fill")
                        .foregroundStyle(SBTheme.accent)
                    Text(state.outputDir.path)
                        .font(.system(size: 11.5, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Button("Choose…") {
                        let panel = NSOpenPanel()
                        panel.canChooseDirectories = true
                        panel.canChooseFiles = false
                        panel.canCreateDirectories = true
                        if panel.runModal() == .OK, let url = panel.url {
                            state.outputDir = url
                        }
                    }
                    .controlSize(.small)
                }
                .padding(10)
                .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.cardSurface))
                .overlay(RoundedRectangle(cornerRadius: 9, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.75))

                HStack(spacing: 8) {
                    TogglePill(title: "Tool Calls", icon: "wrench.and.screwdriver", isOn: $state.includeTools)
                    TogglePill(title: "Reasoning", icon: "brain", isOn: $state.includeReasoning)
                    TogglePill(title: "System Notices", icon: "gearshape", isOn: $state.includeDeveloper)
                    Spacer()
                }
                .padding(.top, 2)
            }
            .padding(14)
            .background(RoundedRectangle(cornerRadius: 13, style: .continuous).fill(SBTheme.subtleFill))
            .overlay(RoundedRectangle(cornerRadius: 13, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.75))

            if let res = state.exportResult {
                HStack(spacing: 10) {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 16))
                        .foregroundStyle(.green)
                    VStack(alignment: .leading, spacing: 1) {
                        Text("Exported \(res.count) session(s)")
                            .font(.system(size: 12.5, weight: .semibold))
                        Text(res.output_dir)
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                    Spacer()
                    Button("Reveal in Finder") {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: res.output_dir)
                    }
                    .controlSize(.small)
                }
                .padding(12)
                .background(RoundedRectangle(cornerRadius: 11, style: .continuous).fill(Color.green.opacity(0.12)))
                .overlay(RoundedRectangle(cornerRadius: 11, style: .continuous).strokeBorder(Color.green.opacity(0.3), lineWidth: 0.75))
            }

            if let errorMsg = state.errorMsg {
                Text(errorMsg)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.red)
            }

            HStack {
                Spacer()
                Button("Cancel") { onClose() }
                    .keyboardShortcut(.cancelAction)
                Button {
                    Task { await runExport() }
                } label: {
                    HStack(spacing: 6) {
                        if state.isRunning {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "arrow.down.doc.fill")
                            Text("Export Files")
                                .fontWeight(.semibold)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 7)
                    .foregroundStyle(.white)
                    .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.brandGradient))
                }
                .buttonStyle(.plain)
                .disabled(state.isRunning || vm.targetSessionIDsForAction.isEmpty)
            }
        }
        .padding(22)
        .frame(minWidth: 540, idealWidth: 560, maxWidth: 620)
        .background(SBTheme.canvas)
    }

    private func runExport() async {
        state.isRunning = true
        state.errorMsg = nil
        defer { state.isRunning = false }
        do {
            state.exportResult = try await BridgeRunner.shared.exportSessions(
                selection: vm.selection,
                sessionIds: vm.targetSessionIDsForAction,
                outputDir: state.outputDir,
                format: state.format,
                includeTools: state.includeTools,
                includeReasoning: state.includeReasoning,
                includeDeveloper: state.includeDeveloper
            )
        } catch {
            state.errorMsg = error.localizedDescription
        }
    }
}

@MainActor
final class MigrateSheetState: ObservableObject {
    @Published var targetHarness: String = "t3"
    @Published var dryRun: Bool = true
    @Published var overwrite: Bool = false
    @Published var maxMessages: Int = 200
    @Published var includeTools: Bool = false
    @Published var includeReasoning: Bool = false
    @Published var agyMode: String = "local"
    @Published var agyModel: String = "Gemini 3.8 Flash"
    @Published var t3Provider: String = ""
    @Published var targetPathOverride: String = ""
    @Published var showAdvanced: Bool = false
    @Published var runningAppName: String?

    @Published var isRunning: Bool = false
    @Published var importResponse: ImportResponse?
    @Published var errorMsg: String?

    func refreshRunningAppStatus(for harness: String) {
        let apps = NSWorkspace.shared.runningApplications
        if harness == "antigravity" && agyMode == "local" {
            if let found = apps.first(where: {
                ($0.localizedName ?? "").localizedCaseInsensitiveContains("Antigravity")
                    || ($0.bundleIdentifier ?? "").localizedCaseInsensitiveContains("antigravity")
            }) {
                runningAppName = found.localizedName ?? "Antigravity"
                return
            }
        } else if harness == "t3" {
            if let found = apps.first(where: {
                ($0.localizedName ?? "").localizedCaseInsensitiveContains("T3 Code")
                    || ($0.bundleIdentifier ?? "").localizedCaseInsensitiveContains("t3")
            }) {
                runningAppName = found.localizedName ?? "T3 Code"
                return
            }
        } else if harness == "opencode" {
            if let found = apps.first(where: {
                ($0.localizedName ?? "").localizedCaseInsensitiveContains("OpenCode")
                    || ($0.bundleIdentifier ?? "").localizedCaseInsensitiveContains("opencode")
            }) {
                runningAppName = found.localizedName ?? "OpenCode"
                return
            }
        }
        runningAppName = nil
    }

    func quitTargetApp() {
        let apps = NSWorkspace.shared.runningApplications
        for app in apps {
            let name = app.localizedName ?? ""
            let bid = app.bundleIdentifier ?? ""
            let matchesAgy = targetHarness == "antigravity"
                && (name.localizedCaseInsensitiveContains("Antigravity") || bid.localizedCaseInsensitiveContains("antigravity"))
            let matchesT3 = targetHarness == "t3"
                && (name.localizedCaseInsensitiveContains("T3 Code") || bid.localizedCaseInsensitiveContains("t3"))
            let matchesOC = targetHarness == "opencode"
                && (name.localizedCaseInsensitiveContains("OpenCode") || bid.localizedCaseInsensitiveContains("opencode"))
            if matchesAgy || matchesT3 || matchesOC {
                app.terminate()
            }
        }
        for delay in [0.9, 1.8] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                guard let self else { return }
                self.refreshRunningAppStatus(for: self.targetHarness)
            }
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

    private let writableHarnesses: [(id: String, name: String, subtitle: String, icon: String)] = [
        ("t3", "T3 Code", "v1_import · SQLite", "square.stack.3d.up"),
        ("antigravity", "Antigravity", "Native Desktop & Proto", "atom"),
        ("codex", "Codex", "Rollout JSONL", "terminal"),
        ("claude", "Claude Code", "Projects JSONL", "sparkles"),
        ("cursor", "Cursor / Grok", "Daemon SQLite", "cursorarrow.rays"),
        ("opencode", "OpenCode", "opencode.db", "chevron.left.forwardslash.chevron.right"),
    ]

    private var sourceBadgeLabel: String {
        let distinct = Set(vm.targetSessionsForAction.map(\.harnessDisplayName))
        if distinct.count == 1, let only = distinct.first {
            return only
        }
        return "\(vm.targetSessionsCount) Selected"
    }

    private var targetItem: (id: String, name: String, subtitle: String, icon: String) {
        writableHarnesses.first(where: { $0.id == state.targetHarness }) ?? writableHarnesses[0]
    }

    var body: some View {
        let targetColor = HarnessInfo.accentColor(for: state.targetHarness)
        VStack(alignment: .leading, spacing: 16) {
            // Header + Visual Flow Bridge
            HStack(alignment: .center) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Cross-Harness Migration")
                        .font(.system(size: 16.5, weight: .bold))
                        .tracking(-0.2)
                    HStack(spacing: 8) {
                        Text(sourceBadgeLabel)
                            .font(.system(size: 11, weight: .semibold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(Capsule().fill(SBTheme.subtleFill))
                        Image(systemName: "arrow.right")
                            .font(.system(size: 10.5, weight: .bold))
                            .foregroundStyle(.secondary)
                        HStack(spacing: 5) {
                            Image(systemName: targetItem.icon)
                                .font(.system(size: 10.5, weight: .semibold))
                            Text(targetItem.name)
                                .font(.system(size: 11, weight: .bold))
                        }
                        .foregroundStyle(targetColor)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Capsule().fill(targetColor.opacity(0.15)))

                        Text("· \(vm.targetSessionsCount) session(s)")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Button { onClose() } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11, weight: .bold))
                        .foregroundStyle(.secondary)
                        .frame(width: 26, height: 26)
                        .background(Circle().fill(SBTheme.subtleFill))
                }
                .buttonStyle(.plain)
            }

            // Target Grid
            VStack(alignment: .leading, spacing: 8) {
                SheetSectionLabel(title: "SELECT TARGET HARNESS")

                LazyVGrid(columns: [GridItem(.flexible(), spacing: 8), GridItem(.flexible(), spacing: 8), GridItem(.flexible(), spacing: 8)], spacing: 8) {
                    ForEach(writableHarnesses, id: \.id) { item in
                        let selected = state.targetHarness == item.id
                        let color = HarnessInfo.accentColor(for: item.id)
                        Button {
                            withAnimation(.easeOut(duration: 0.14)) {
                                state.targetHarness = item.id
                            }
                        } label: {
                            HStack(spacing: 9) {
                                ZStack {
                                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                                        .fill(selected ? color : color.opacity(0.15))
                                        .frame(width: 30, height: 30)
                                    Image(systemName: item.icon)
                                        .font(.system(size: 13, weight: .semibold))
                                        .foregroundStyle(selected ? .white : color)
                                }
                                VStack(alignment: .leading, spacing: 1.5) {
                                    Text(item.name)
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundStyle(.primary)
                                        .lineLimit(1)
                                    Text(item.subtitle)
                                        .font(.system(size: 9.5))
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                                Spacer(minLength: 0)
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 8.5)
                            .background(
                                RoundedRectangle(cornerRadius: 11, style: .continuous)
                                    .fill(selected ? SBTheme.elevatedSurface : SBTheme.cardSurface)
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 11, style: .continuous)
                                    .strokeBorder(selected ? color : SBTheme.hairline, lineWidth: selected ? 1.5 : 0.75)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            // Running Target Warning
            if let appName = state.runningAppName,
               state.targetPathOverride.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                HStack(spacing: 10) {
                    Circle()
                        .fill(Color.orange)
                        .frame(width: 8, height: 8)
                    Text("**\(appName)** is open. Quit it before importing so it refreshes its sidebar cleanly without overwriting changes on exit.")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.primary)
                    Spacer()
                    Button("Quit \(appName)") {
                        state.quitTargetApp()
                    }
                    .controlSize(.small)
                    .buttonStyle(.borderedProminent)
                    .tint(.orange)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 9)
                .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color.orange.opacity(0.13)))
                .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(Color.orange.opacity(0.35), lineWidth: 0.75))
            }

            // Configuration Studio Card
            VStack(alignment: .leading, spacing: 11) {
                HStack(spacing: 8) {
                    TogglePill(title: "Dry Run", icon: "eye", isOn: $state.dryRun)
                    TogglePill(title: "Overwrite Existing", icon: "arrow.triangle.2.circlepath", isOn: $state.overwrite)
                    TogglePill(title: "Tools", icon: "wrench.and.screwdriver", isOn: $state.includeTools)
                    TogglePill(title: "Reasoning", icon: "brain", isOn: $state.includeReasoning)

                    Spacer()

                    HStack(spacing: 5) {
                        Text("Cap")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(.secondary)
                        Picker("Max Msgs", selection: $state.maxMessages) {
                            Text("50 msgs").tag(50)
                            Text("200 msgs").tag(200)
                            Text("500 msgs").tag(500)
                            Text("Unlimited").tag(0)
                        }
                        .labelsHidden()
                        .pickerStyle(.menu)
                        .controlSize(.small)
                    }
                }

                if state.targetHarness == "t3" {
                    Rectangle().fill(SBTheme.hairline).frame(height: 1)
                    HStack(spacing: 8) {
                        Text("T3 Provider")
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundStyle(.secondary)
                        Spacer()
                        ForEach([("", "Auto"), ("codex", "Codex"), ("claudeAgent", "Claude"), ("antigravity", "Antigravity")], id: \.0) { pid, label in
                            let selected = state.t3Provider == pid
                            Button {
                                state.t3Provider = pid
                            } label: {
                                Text(label)
                                    .font(.system(size: 11, weight: selected ? .semibold : .medium))
                                    .padding(.horizontal, 10)
                                    .padding(.vertical, 4.5)
                                    .background(
                                        Capsule(style: .continuous)
                                            .fill(selected ? SBTheme.accent : SBTheme.cardSurface)
                                    )
                                    .overlay(
                                        Capsule(style: .continuous)
                                            .strokeBorder(selected ? Color.clear : SBTheme.hairline, lineWidth: 0.75)
                                    )
                                    .foregroundStyle(selected ? .white : .primary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                if state.targetHarness == "antigravity" {
                    Rectangle().fill(SBTheme.hairline).frame(height: 1)
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 8) {
                            Text("Antigravity Mode")
                                .font(.system(size: 11.5, weight: .semibold))
                                .foregroundStyle(.secondary)
                            Spacer()
                            ForEach([("local", "Native App"), ("cli", "CLI"), ("bundle", "Bundle"), ("api", "API")], id: \.0) { modeId, label in
                                let selected = state.agyMode == modeId
                                Button {
                                    state.agyMode = modeId
                                } label: {
                                    Text(label)
                                        .font(.system(size: 11, weight: selected ? .semibold : .medium))
                                        .padding(.horizontal, 10)
                                        .padding(.vertical, 4.5)
                                        .background(
                                            Capsule(style: .continuous)
                                                .fill(selected ? targetColor : SBTheme.cardSurface)
                                        )
                                        .overlay(
                                            Capsule(style: .continuous)
                                                .strokeBorder(selected ? Color.clear : SBTheme.hairline, lineWidth: 0.75)
                                        )
                                        .foregroundStyle(selected ? .white : .primary)
                                }
                                .buttonStyle(.plain)
                            }
                        }

                        if state.agyMode == "cli" || state.agyMode == "api" {
                            HStack(spacing: 8) {
                                Text("Model")
                                    .font(.system(size: 11.5, weight: .medium))
                                    .foregroundStyle(.secondary)
                                TextField("Gemini 3.8 Flash", text: $state.agyModel)
                                    .textFieldStyle(.roundedBorder)
                                    .font(.system(size: 11.5))
                                ForEach(["Gemini 3.8 Flash", "Gemini Hydrogen"], id: \.self) { preset in
                                    Button(preset) { state.agyModel = preset }
                                        .buttonStyle(.bordered)
                                        .controlSize(.small)
                                }
                            }
                        }
                    }
                }

                DisclosureGroup("Custom Target Path Override", isExpanded: $state.showAdvanced) {
                    TextField("Optional SQLite file or target directory path", text: $state.targetPathOverride)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11.5, design: .monospaced))
                        .padding(.top, 6)
                }
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.secondary)
            }
            .padding(13)
            .background(RoundedRectangle(cornerRadius: 13, style: .continuous).fill(SBTheme.subtleFill))
            .overlay(RoundedRectangle(cornerRadius: 13, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.75))
            .onAppear { state.refreshRunningAppStatus(for: state.targetHarness) }
            .onChange(of: state.targetHarness) { _, next in state.refreshRunningAppStatus(for: next) }
            .onChange(of: state.agyMode) { _, _ in state.refreshRunningAppStatus(for: state.targetHarness) }

            if let errorMsg = state.errorMsg {
                Text(errorMsg)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.red)
            }

            if let resp = state.importResponse {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        SheetSectionLabel(title: "MIGRATION RESULTS")
                        Spacer()
                        ForEach(resp.summary.sorted(by: { $0.key < $1.key }), id: \.key) { key, val in
                            Text("\(key.uppercased()): \(val)")
                                .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                                .padding(.horizontal, 7)
                                .padding(.vertical, 2)
                                .background(Capsule().fill(statusColor(key).opacity(0.15)))
                                .foregroundStyle(statusColor(key))
                        }
                    }

                    ScrollView {
                        VStack(spacing: 5) {
                            ForEach(resp.results) { r in
                                HStack(spacing: 8) {
                                    Text(r.status.uppercased())
                                        .font(.system(size: 9, weight: .bold))
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 2.5)
                                        .background(Capsule().fill(statusColor(r.status).opacity(0.16)))
                                        .foregroundStyle(statusColor(r.status))

                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(r.title)
                                            .font(.system(size: 11.5, weight: .semibold))
                                            .lineLimit(1)
                                        Text(r.error ?? r.detail)
                                            .font(.system(size: 10, design: .monospaced))
                                            .foregroundStyle(.secondary)
                                            .lineLimit(1)
                                            .truncationMode(.middle)
                                    }
                                    Spacer()
                                    Text("\(r.message_count) msgs")
                                        .font(.system(size: 10.5, design: .monospaced))
                                        .foregroundStyle(.secondary)
                                }
                                .padding(.horizontal, 10)
                                .padding(.vertical, 7)
                                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.cardSurface))
                                .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.6))
                            }
                        }
                    }
                    .frame(maxHeight: 185)
                }
            }

            HStack {
                if state.dryRun {
                    Label("Preview mode enabled — no files modified", systemImage: "shield.lefthalf.filled")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                } else if state.targetHarness == "opencode", state.importResponse != nil,
                          FileManager.default.fileExists(atPath: "/Applications/OpenCode.app") {
                    Button {
                        if state.runningAppName != nil {
                            state.quitTargetApp()
                            DispatchQueue.main.asyncAfter(deadline: .now() + 1.4) {
                                state.openOpenCodeApp()
                            }
                        } else {
                            state.openOpenCodeApp()
                        }
                    } label: {
                        Label(
                            state.runningAppName != nil ? "Relaunch OpenCode" : "Open OpenCode",
                            systemImage: "arrow.up.forward.app"
                        )
                    }
                    .controlSize(.small)
                    .buttonStyle(.bordered)
                }
                Spacer()
                Button("Close") { onClose() }
                    .keyboardShortcut(.cancelAction)

                Button {
                    Task { await runMigrate() }
                } label: {
                    HStack(spacing: 6) {
                        if state.isRunning {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: state.dryRun ? "play.circle.fill" : "arrow.left.arrow.right")
                            Text(state.dryRun ? "Preview Migration" : "Migrate Now")
                                .fontWeight(.bold)
                        }
                    }
                    .padding(.horizontal, 15)
                    .padding(.vertical, 7.5)
                    .foregroundStyle(.white)
                    .background(
                        RoundedRectangle(cornerRadius: 9, style: .continuous)
                            .fill(SBTheme.brandGradient)
                    )
                    .shadow(color: SBTheme.accent.opacity(0.28), radius: 6, y: 2)
                }
                .buttonStyle(.plain)
                .disabled(state.isRunning || vm.targetSessionIDsForAction.isEmpty)
            }
        }
        .padding(22)
        .frame(minWidth: 600, idealWidth: 620, maxWidth: 680)
        .background(SBTheme.canvas)
    }

    private func statusColor(_ status: String) -> Color {
        switch status {
        case "imported", "overwritten", "bundled": return .green
        case "dry_run": return SBTheme.accent
        case "skipped_existing": return .orange
        default: return .red
        }
    }

    private func runMigrate() async {
        state.isRunning = true
        state.errorMsg = nil
        defer { state.isRunning = false }
        do {
            state.importResponse = try await BridgeRunner.shared.importSessions(
                selection: vm.selection,
                sessionIds: vm.targetSessionIDsForAction,
                toHarness: state.targetHarness,
                dryRun: state.dryRun,
                overwrite: state.overwrite,
                maxMessages: state.maxMessages,
                includeTools: state.includeTools,
                includeReasoning: state.includeReasoning,
                agyMode: state.agyMode,
                model: state.targetHarness == "antigravity" && (state.agyMode == "cli" || state.agyMode == "api") ? state.agyModel : nil,
                t3Provider: state.t3Provider.isEmpty ? nil : state.t3Provider,
                targetPath: state.targetPathOverride
            )
            state.refreshRunningAppStatus(for: state.targetHarness)
            if !state.dryRun {
                await vm.loadHarnesses()
            }
        } catch {
            state.errorMsg = error.localizedDescription
        }
    }
}

struct SheetSectionLabel: View {
    let title: String

    var body: some View {
        Text(title)
            .font(.system(size: 10, weight: .bold))
            .tracking(0.6)
            .foregroundStyle(.tertiary)
    }
}
