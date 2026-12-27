import AppKit
import SwiftUI

@MainActor
final class DeleteSheetState: ObservableObject {
    @Published var permanent: Bool = false
    @Published var openApps: [String: String] = [:]
    @Published var isRunning: Bool = false
    @Published var isPreviewResult: Bool = false
    @Published var response: DeleteResponse?
    @Published var errorMsg: String?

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
            if let found = runningApps(for: harness).first {
                next[harness] = found.localizedName ?? app.name
            }
        }
        if next != openApps { openApps = next }
    }

    func quitApps(for harnesses: [String]) {
        for harness in harnesses { runningApps(for: harness).forEach { $0.terminate() } }
        for delay in [0.9, 1.8] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in self?.refreshOpenApps() }
        }
    }
}

struct DeleteSheet: View {
    @ObservedObject var vm: BridgeViewModel
    let onClose: () -> Void

    @StateObject private var state = DeleteSheetState()

    private var targets: [SessionSummary] { vm.targetSessionsForAction }
    private var count: Int { targets.count }
    private var noun: String { count == 1 ? "session" : "sessions" }

    private var affectedHarnesses: [String] {
        var seen: [String] = []
        for s in targets where !seen.contains(s.harness) { seen.append(s.harness) }
        return seen
    }

    private var conflictingHarnesses: [String] {
        affectedHarnesses.filter { state.openApps[$0] != nil }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Delete \(count) \(noun)")
                .font(SBFont.title)
                .foregroundStyle(SBTheme.ink)
            Text(state.permanent
                ? "Removes files permanently and deletes SQLite rows (after creating a .bak backup)."
                : "Moves session files to macOS Trash and deletes SQLite rows (after creating a .bak backup).")
                .font(SBFont.label)
                .foregroundStyle(SBTheme.inkSecondary)
                .padding(.top, 5)
                .padding(.bottom, 16)

            if let resp = state.response, !state.isPreviewResult {
                finished(resp).transition(.arrive)
            } else {
                content.transition(.arrive)
            }

            if let error = state.errorMsg {
                Text(error)
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.failure)
                    .textSelection(.enabled)
                    .padding(.top, 12)
            }

            HStack(spacing: 8) {
                if state.response == nil || state.isPreviewResult {
                    Button(state.isRunning ? "Working…" : "Preview") {
                        Task { await runDelete(dryRun: true) }
                    }
                    .buttonStyle(SBButtonStyle(large: true))
                    .disabled(state.isRunning || count == 0)
                }
                Spacer()
                if state.response != nil && !state.isPreviewResult {
                    Button("Done") { onClose() }
                        .keyboardShortcut(.defaultAction)
                        .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                } else {
                    Button("Cancel") { onClose() }
                        .keyboardShortcut(.cancelAction)
                        .buttonStyle(SBButtonStyle(large: true))
                    Button(state.isRunning
                        ? "Deleting…"
                        : (state.permanent ? "Delete permanently" : "Move to Trash & Delete")) {
                        Task { await runDelete(dryRun: false) }
                    }
                    .buttonStyle(SBButtonStyle(kind: .destructive, large: true))
                    .disabled(state.isRunning || count == 0)
                }
            }
            .padding(.top, 20)
        }
        .padding(24)
        .frame(width: 560)
        .background(SBTheme.canvas)
        .tint(SBTheme.accent)
        .onAppear { state.refreshOpenApps() }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: 14) {
            if !conflictingHarnesses.isEmpty {
                let names = conflictingHarnesses.compactMap { state.openApps[$0] }.joined(separator: ", ")
                HStack(spacing: 10) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(SBTheme.warning)
                    Text("\(names) is running. Quit it before deleting so its database isn't overwritten.")
                        .font(SBFont.small)
                        .foregroundStyle(SBTheme.ink)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 4)
                    Button("Quit") { state.quitApps(for: conflictingHarnesses) }
                        .buttonStyle(SBButtonStyle())
                }
                .padding(11)
                .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.warning.opacity(0.12)))
            }

            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(targets.prefix(30)) { item in
                        HStack(spacing: 9) {
                            HarnessGlyph(harness: item.harness, size: 20)
                            VStack(alignment: .leading, spacing: 1) {
                                Text(item.title.isEmpty ? "Untitled session" : item.title)
                                    .font(SBFont.label)
                                    .foregroundStyle(SBTheme.ink)
                                    .lineLimit(1)
                                Text("\(item.harnessDisplayName) · \(item.workspaceName) · \(item.messages) msgs")
                                    .font(SBFont.small)
                                    .foregroundStyle(SBTheme.inkTertiary)
                                    .lineLimit(1)
                            }
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6)
                        .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(SBTheme.wash))
                    }
                    if targets.count > 30 {
                        Text("… and \(targets.count - 30) more")
                            .font(SBFont.small)
                            .foregroundStyle(SBTheme.inkTertiary)
                            .padding(.horizontal, 10)
                    }
                }
            }
            .frame(maxHeight: 190)

            Toggle("Delete files permanently instead of moving to macOS Trash", isOn: $state.permanent)
                .font(SBFont.label)
                .toggleStyle(.checkbox)

            if let preview = state.response, state.isPreviewResult {
                let matched = preview.summary["dry_run"] ?? 0
                let missing = preview.summary["not_found"] ?? 0
                let previewTarget = preview.results.first?.removed_paths.first
                    ?? preview.results.first.flatMap { $0.detail.isEmpty ? nil : $0.detail }
                VStack(alignment: .leading, spacing: 4) {
                    Text("Preview: \(matched) session\(matched == 1 ? "" : "s") ready to delete\(missing > 0 ? ", \(missing) not found" : "").")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(SBTheme.ink)
                    if let target = previewTarget {
                        Text(target)
                            .font(SBFont.small)
                            .foregroundStyle(SBTheme.inkTertiary)
                            .lineLimit(2)
                            .truncationMode(.middle)
                    }
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.wash))
            }
        }
        .disabled(state.isRunning)
    }

    private func finished(_ result: DeleteResponse) -> some View {
        let trashed = result.summary["trashed"] ?? 0
        let deleted = result.summary["deleted"] ?? 0
        let notFound = result.summary["not_found"] ?? 0
        let errors = result.summary["error"] ?? 0
        let totalRemoved = trashed + deleted
        let failedItems = result.results.filter { $0.status == "error" }

        var parts: [String] = []
        if trashed > 0 { parts.append("\(trashed) moved to macOS Trash") }
        if deleted > 0 { parts.append("\(deleted) removed from databases/disk") }
        if notFound > 0 { parts.append("\(notFound) not found") }
        if errors > 0 { parts.append("\(errors) failed") }
        let detailLine = parts.isEmpty ? "No sessions were modified." : parts.joined(separator: ", ") + "."

        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Image(systemName: (errors > 0 || notFound > 0) ? "exclamationmark.triangle" : "checkmark")
                    .font(.system(size: 12, weight: .bold))
                    .foregroundStyle(errors > 0 ? SBTheme.failure : (notFound > 0 ? SBTheme.warning : SBTheme.success))
                VStack(alignment: .leading, spacing: 3) {
                    Text(errors > 0 && totalRemoved == 0
                        ? "Failed to delete \(errors) \(errors == 1 ? "session" : "sessions")"
                        : "Removed \(totalRemoved) \(totalRemoved == 1 ? "session" : "sessions")")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(SBTheme.ink)
                    Text(detailLine)
                        .font(SBFont.small)
                        .foregroundStyle(SBTheme.inkSecondary)
                }
            }
            if !failedItems.isEmpty {
                ScrollView {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(failedItems) { item in
                            VStack(alignment: .leading, spacing: 2) {
                                Text("\(item.title.isEmpty ? item.session_id : item.title) (\(HarnessInfo.displayName(for: item.harness)))")
                                    .font(.system(size: 12, weight: .medium))
                                    .foregroundStyle(SBTheme.ink)
                                    .lineLimit(1)
                                Text(item.error ?? "Unknown error")
                                    .font(SBFont.small)
                                    .foregroundStyle(SBTheme.failure)
                                    .textSelection(.enabled)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
                .frame(maxHeight: 120)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.wash))
    }

    private func runDelete(dryRun: Bool) async {
        state.isRunning = true
        state.errorMsg = nil
        defer { state.isRunning = false }

        let grouped = Dictionary(grouping: targets, by: \.harness)
        let harnesses = grouped.keys.sorted()
        var allResults: [DeleteResultDTO] = []
        var combinedSummary: [String: Int] = [:]

        do {
            for h in harnesses {
                let ids = (grouped[h] ?? []).map(\.session_id)
                let resp = try await BridgeRunner.shared.deleteSessions(
                    harnesses: [h],
                    sessionIds: ids,
                    dryRun: dryRun,
                    permanent: state.permanent
                )
                allResults.append(contentsOf: resp.results)
                for (k, v) in resp.summary {
                    combinedSummary[k, default: 0] += v
                }
            }
            let combined = DeleteResponse(summary: combinedSummary, results: allResults)
            state.response = combined
            state.isPreviewResult = dryRun

            if !dryRun {
                let removedKeys = Set(
                    allResults
                        .filter { $0.status == "trashed" || $0.status == "deleted" }
                        .map { "\($0.harness)::\($0.session_id)" }
                )
                await vm.reloadAfterDelete(deletedIDs: removedKeys)
                let total = removedKeys.count
                if total > 0 {
                    vm.showToast("Deleted \(total) \(total == 1 ? "session" : "sessions")")
                }
            }
        } catch {
            state.errorMsg = error.localizedDescription
        }
    }
}
