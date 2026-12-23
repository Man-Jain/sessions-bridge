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
        VStack(alignment: .leading, spacing: 16) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Export Sessions")
                        .font(.system(size: 16, weight: .bold))
                    Text("\(vm.targetSessionsCount) session(s) selected")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("Close") { onClose() }
                    .keyboardShortcut(.cancelAction)
            }

            VStack(alignment: .leading, spacing: 10) {
                Text("FORMAT")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(.secondary)

                LazyVGrid(columns: [GridItem(.adaptive(minimum: 94), spacing: 8)], spacing: 8) {
                    ForEach(formatOptions, id: \.id) { opt in
                        let selected = state.format == opt.id
                        Button {
                            state.format = opt.id
                        } label: {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(opt.title)
                                    .font(.system(size: 12, weight: selected ? .semibold : .medium))
                                    .foregroundStyle(selected ? .white : .primary)
                                    .lineLimit(1)
                                Text(opt.subtitle)
                                    .font(.system(size: 10, design: .monospaced))
                                    .foregroundStyle(selected ? Color.white.opacity(0.85) : .secondary)
                                    .lineLimit(1)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 8)
                            .background(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .fill(selected ? Color.indigo : Color.primary.opacity(0.05))
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .strokeBorder(selected ? Color.indigo : Color.primary.opacity(0.08), lineWidth: 0.75)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
            .padding(12)
            .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Color.primary.opacity(0.04)))

            VStack(alignment: .leading, spacing: 8) {
                Text("DESTINATION FOLDER")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(.secondary)

                HStack(spacing: 10) {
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
                }
            }
            .padding(12)
            .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Color.primary.opacity(0.04)))

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible()), GridItem(.flexible())], alignment: .leading, spacing: 8) {
                Toggle("Include Tools", isOn: $state.includeTools)
                Toggle("Reasoning", isOn: $state.includeReasoning)
                Toggle("System Msgs", isOn: $state.includeDeveloper)
            }
            .font(.system(size: 12))
            .padding(.horizontal, 2)

            if let res = state.exportResult {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                    Text("Exported \(res.count) session(s) to \(res.output_dir)")
                        .font(.system(size: 12))
                        .lineLimit(2)
                    Spacer()
                    Button("Reveal in Finder") {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: res.output_dir)
                    }
                }
                .padding(10)
                .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Color.green.opacity(0.12)))
            }

            if let errorMsg = state.errorMsg {
                Text(errorMsg)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.red)
            }

            HStack {
                Spacer()
                Button {
                    Task { await runExport() }
                } label: {
                    if state.isRunning {
                        ProgressView().controlSize(.small)
                    } else {
                        Text("Export Now")
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(state.isRunning || vm.targetSessionIDsForAction.isEmpty)
            }
        }
        .padding(22)
        .frame(minWidth: 520, idealWidth: 540, maxWidth: 620)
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
            if matchesAgy || matchesT3 {
                app.terminate()
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
            guard let self else { return }
            self.refreshRunningAppStatus(for: self.targetHarness)
        }
    }
}

struct MigrateSheet: View {
    @ObservedObject var vm: BridgeViewModel
    let onClose: () -> Void

    @StateObject private var state = MigrateSheetState()

    private let writableHarnesses: [(id: String, name: String, icon: String)] = [
        ("t3", "T3 Code", "square.stack.3d.up"),
        ("claude", "Claude Code", "sparkles"),
        ("codex", "Codex", "terminal"),
        ("antigravity", "Antigravity", "atom"),
        ("cursor", "Grok Build / Cursor", "cursorarrow.rays"),
        ("opencode", "OpenCode", "chevron.left.forwardslash.chevron.right"),
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Migrate / Import Sessions")
                        .font(.system(size: 16, weight: .bold))
                    Text("Import \(vm.targetSessionsCount) selected session(s) into another harness")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("Close") { onClose() }
                    .keyboardShortcut(.cancelAction)
            }

            VStack(alignment: .leading, spacing: 8) {
                Text("TARGET HARNESS")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(.secondary)

                LazyVGrid(columns: [GridItem(.adaptive(minimum: 112), spacing: 8)], spacing: 8) {
                    ForEach(writableHarnesses, id: \.id) { item in
                        let selected = state.targetHarness == item.id
                        let color = HarnessInfo.accentColor(for: item.id)
                        Button {
                            state.targetHarness = item.id
                        } label: {
                            HStack(spacing: 6) {
                                Image(systemName: item.icon)
                                    .font(.system(size: 11.5))
                                    .foregroundStyle(selected ? .white : color)
                                Text(item.name)
                                    .font(.system(size: 12, weight: selected ? .semibold : .medium))
                                    .foregroundStyle(selected ? .white : .primary)
                                Spacer()
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 8)
                            .background(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .fill(selected ? color : Color.primary.opacity(0.045))
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .strokeBorder(selected ? color : Color.primary.opacity(0.08), lineWidth: 0.75)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 18) {
                    Toggle("Dry Run (Preview Only)", isOn: $state.dryRun)
                    Toggle("Overwrite Existing", isOn: $state.overwrite)
                    Spacer()
                }
                .font(.system(size: 12))

                HStack(spacing: 18) {
                    Toggle("Include Tools", isOn: $state.includeTools)
                    Toggle("Include Reasoning", isOn: $state.includeReasoning)
                    Spacer()
                    HStack(spacing: 6) {
                        Text("Max Msgs:")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                        TextField("200", value: $state.maxMessages, format: .number)
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 64)
                    }
                }
                .font(.system(size: 12))

                if state.targetHarness == "t3" {
                    HStack(spacing: 8) {
                        Text("T3 Provider:")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                        ForEach([("", "Auto"), ("codex", "Codex"), ("claudeAgent", "Claude Code"), ("antigravity", "Antigravity")], id: \.0) { pid, label in
                            let selected = state.t3Provider == pid
                            Button {
                                state.t3Provider = pid
                            } label: {
                                Text(label)
                                    .font(.system(size: 11.5, weight: selected ? .semibold : .medium))
                                    .padding(.horizontal, 10)
                                    .padding(.vertical, 5)
                                    .background(
                                        Capsule(style: .continuous)
                                            .fill(selected ? Color.indigo : Color.primary.opacity(0.06))
                                    )
                                    .foregroundStyle(selected ? .white : .primary)
                            }
                            .buttonStyle(.plain)
                        }
                        Spacer()
                    }
                }

                if state.targetHarness == "antigravity" {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 8) {
                            Text("Antigravity Mode:")
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                            ForEach([("local", "Native (App)"), ("cli", "CLI (agy)"), ("bundle", "Bundle (MD)"), ("api", "API")], id: \.0) { modeId, label in
                                let selected = state.agyMode == modeId
                                Button {
                                    state.agyMode = modeId
                                } label: {
                                    Text(label)
                                        .font(.system(size: 11.5, weight: selected ? .semibold : .medium))
                                        .padding(.horizontal, 10)
                                        .padding(.vertical, 5)
                                        .background(
                                            Capsule(style: .continuous)
                                                .fill(selected ? Color.indigo : Color.primary.opacity(0.06))
                                        )
                                        .foregroundStyle(selected ? .white : .primary)
                                }
                                .buttonStyle(.plain)
                            }
                            Spacer()
                        }

                        if state.agyMode == "local" {
                            Text("Writes directly into ~/.gemini/antigravity (conversations, annotations, SQLite & agyhub_summaries_proto.pb).")
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                        } else if state.agyMode == "bundle" {
                            Text("Bundle saves Markdown files only (~/.gemini/antigravity/imported_chats). Use Native (App) or CLI to open chats inside Antigravity.")
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                        } else {
                            HStack(spacing: 8) {
                                Text("Model:")
                                    .font(.system(size: 12))
                                    .foregroundStyle(.secondary)
                                TextField("Gemini 3.8 Flash", text: $state.agyModel)
                                    .textFieldStyle(.roundedBorder)
                                    .font(.system(size: 11.5))
                                ForEach(["Gemini 3.8 Flash", "Gemini Hydrogen"], id: \.self) { preset in
                                    Button(preset) {
                                        state.agyModel = preset
                                    }
                                    .buttonStyle(.bordered)
                                    .controlSize(.small)
                                }
                            }
                        }
                    }
                }

                TextField("Optional target path / SQLite DB override", text: $state.targetPathOverride)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 11.5))

                if let appName = state.runningAppName, state.targetPathOverride.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    HStack(spacing: 8) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                        Text("\(appName) is currently running. Quit it before importing so it refreshes cleanly and does not overwrite the sidebar index.")
                            .font(.system(size: 11))
                            .foregroundStyle(.primary)
                        Spacer()
                        Button("Quit \(appName)") {
                            state.quitTargetApp()
                        }
                        .controlSize(.small)
                    }
                    .padding(8)
                    .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(Color.orange.opacity(0.14)))
                }
            }
            .padding(12)
            .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Color.primary.opacity(0.04)))
            .onAppear { state.refreshRunningAppStatus(for: state.targetHarness) }
            .onChange(of: state.targetHarness) { next in state.refreshRunningAppStatus(for: next) }
            .onChange(of: state.agyMode) { _ in state.refreshRunningAppStatus(for: state.targetHarness) }

            if let errorMsg = state.errorMsg {
                Text(errorMsg)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.red)
            }

            if let resp = state.importResponse {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Results (\(resp.results.count))")
                        .font(.system(size: 11.5, weight: .semibold))
                    ScrollView {
                        VStack(spacing: 6) {
                            ForEach(resp.results) { r in
                                HStack {
                                    Text(r.status.uppercased())
                                        .font(.system(size: 9.5, weight: .bold))
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 2)
                                        .background(Capsule(style: .continuous).fill(statusColor(r.status).opacity(0.18)))
                                        .foregroundStyle(statusColor(r.status))
                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(r.title)
                                            .font(.system(size: 11.5, weight: .medium))
                                            .lineLimit(1)
                                        Text(r.error ?? r.detail)
                                            .font(.system(size: 10, design: .monospaced))
                                            .foregroundStyle(.secondary)
                                            .lineLimit(1)
                                    }
                                    Spacer()
                                    Text("\(r.message_count) msgs")
                                        .font(.system(size: 10.5))
                                        .foregroundStyle(.secondary)
                                }
                                .padding(7)
                                .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(Color.primary.opacity(0.03)))
                            }
                        }
                    }
                    .frame(maxHeight: 150)
                }
            }

            HStack {
                Spacer()
                Button {
                    Task { await runMigrate() }
                } label: {
                    if state.isRunning {
                        ProgressView().controlSize(.small)
                    } else {
                        Text(state.dryRun ? "Run Dry Run" : "Import Now")
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(state.isRunning || vm.targetSessionIDsForAction.isEmpty)
            }
        }
        .padding(22)
        .frame(minWidth: 560, idealWidth: 580, maxWidth: 660)
    }

    private func statusColor(_ status: String) -> Color {
        switch status {
        case "imported", "overwritten", "bundled": return .green
        case "dry_run": return .indigo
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
