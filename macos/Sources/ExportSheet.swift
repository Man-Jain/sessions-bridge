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

    private var count: Int { vm.targetSessionsCount }
    private var noun: String { count == 1 ? "session" : "sessions" }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Export \(count) \(noun)")
                .font(SBFont.title)
                .foregroundStyle(SBTheme.ink)
            Text("Writes readable copies to a folder. The originals aren't touched.")
                .font(SBFont.label)
                .foregroundStyle(SBTheme.inkSecondary)
                .padding(.top, 5)
                .padding(.bottom, 20)

            if let result = state.exportResult {
                finished(result).transition(.arrive)
            } else {
                options.transition(.arrive)
            }

            if let error = state.errorMsg {
                Text(error)
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.failure)
                    .textSelection(.enabled)
                    .padding(.top, 12)
            }

            HStack(spacing: 8) {
                Spacer()
                if let result = state.exportResult {
                    Button("Done") { onClose() }
                        .keyboardShortcut(.cancelAction)
                        .buttonStyle(SBButtonStyle(large: true))
                    Button("Show in Finder") {
                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: result.output_dir)
                    }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                } else {
                    Button("Cancel") { onClose() }
                        .keyboardShortcut(.cancelAction)
                        .buttonStyle(SBButtonStyle(large: true))
                    Button(state.isRunning ? "Exporting…" : "Export") { Task { await runExport() } }
                        .keyboardShortcut(.defaultAction)
                        .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                        .disabled(state.isRunning || count == 0)
                }
            }
            .padding(.top, 24)
        }
        .padding(24)
        .frame(width: 540)
        .background(SBTheme.canvas)
        .tint(SBTheme.accent)
    }

    private var options: some View {
        VStack(alignment: .leading, spacing: 16) {
            SlidingSegments(options: [
                ("both", "MD + text"), ("md", "Markdown"), ("txt", "Text"), ("json", "JSON"), ("all", "All three"),
            ], selection: $state.format)

            HStack(spacing: 10) {
                Image(systemName: "folder")
                    .foregroundStyle(SBTheme.inkSecondary)
                Text((state.outputDir.path as NSString).abbreviatingWithTildeInPath)
                    .font(SBFont.label)
                    .foregroundStyle(SBTheme.ink)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(state.outputDir.path)
                Spacer(minLength: 8)
                Button("Change…") { chooseFolder() }.buttonStyle(SBButtonStyle())
            }
            .padding(.leading, 12)
            .padding(.trailing, 6)
            .frame(height: 40)
            .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.wash))

            HStack(spacing: 20) {
                Text("Also include").foregroundStyle(SBTheme.inkSecondary)
                Toggle("Tool calls", isOn: $state.includeTools)
                Toggle("Reasoning", isOn: $state.includeReasoning)
                Toggle("System messages", isOn: $state.includeDeveloper)
            }
            .font(SBFont.label)
            .toggleStyle(.checkbox)
        }
        .disabled(state.isRunning)
    }

    private func finished(_ result: ExportResponse) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Image(systemName: "checkmark")
                .font(.system(size: 12, weight: .bold))
                .foregroundStyle(SBTheme.success)
            VStack(alignment: .leading, spacing: 3) {
                Text("Exported \(result.count) \(result.count == 1 ? "session" : "sessions")")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(SBTheme.ink)
                Text((result.output_dir as NSString).abbreviatingWithTildeInPath)
                    .font(SBFont.label)
                    .foregroundStyle(SBTheme.inkSecondary)
                    .textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        if panel.runModal() == .OK, let url = panel.url { state.outputDir = url }
    }

    private func runExport() async {
        state.isRunning = true
        state.errorMsg = nil
        defer { state.isRunning = false }
        do {
            let result = try await BridgeRunner.shared.exportSessions(
                selection: vm.sourceForAction,
                sessionIds: vm.targetSessionIDsForAction,
                outputDir: state.outputDir,
                format: state.format,
                includeTools: state.includeTools,
                includeReasoning: state.includeReasoning,
                includeDeveloper: state.includeDeveloper
            )
            withAnimation(SBMotion.swap) { state.exportResult = result }
        } catch {
            state.errorMsg = error.localizedDescription
        }
    }
}
