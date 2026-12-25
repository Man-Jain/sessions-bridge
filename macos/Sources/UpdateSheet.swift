import AppKit
import SwiftUI

struct UpdateSheet: View {
    @ObservedObject var updater: AppUpdater
    let onClose: () -> Void

    @AppStorage(AppUpdater.autoCheckKey) private var autoCheckUpdates = true

    private var byteFormatter: ByteCountFormatter {
        let f = ByteCountFormatter()
        f.countStyle = .file
        return f
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Software Update")
                        .font(SBFont.title)
                        .foregroundStyle(SBTheme.ink)
                    Text("Installed: v\(updater.currentVersionString) (build \(updater.currentBuildNumber)) · GitHub Releases")
                        .font(SBFont.small)
                        .foregroundStyle(SBTheme.inkSecondary)
                }
                Spacer()
                Button("View on GitHub") {
                    NSWorkspace.shared.open(updater.releasesPageURL)
                }
                .buttonStyle(SBButtonStyle(kind: .quiet))
            }
            .padding(.bottom, 18)

            contentCard

            Toggle("Check for updates automatically on launch", isOn: $autoCheckUpdates)
                .font(SBFont.label)
                .toggleStyle(.checkbox)
                .foregroundStyle(SBTheme.inkSecondary)
                .padding(.top, 16)

            footerButtons
                .padding(.top, 20)
        }
        .padding(24)
        .frame(width: 540)
        .background(SBTheme.canvas)
        .tint(SBTheme.accent)
        .task {
            if updater.latestInfo == nil && !updater.phase.isBusy {
                await updater.checkForUpdates(silent: false)
            }
        }
    }

    @ViewBuilder
    private var contentCard: some View {
        switch updater.phase {
        case .idle, .checking:
            HStack(spacing: 12) {
                ProgressView().controlSize(.small)
                Text("Checking \(updater.githubRepo) for updates…")
                    .font(SBFont.label)
                    .foregroundStyle(SBTheme.ink)
                Spacer()
            }
            .padding(16)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(SBTheme.wash))

        case .available:
            if let info = updater.latestInfo {
                releaseDetailCard(info: info, isUpdate: true)
            }

        case .upToDate:
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 10) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(SBTheme.success)
                        .font(.system(size: 16))
                    VStack(alignment: .leading, spacing: 2) {
                        Text("You're up to date")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundStyle(SBTheme.ink)
                        if let info = updater.latestInfo {
                            Text("Latest GitHub release is \(info.displayVersion).")
                                .font(SBFont.small)
                                .foregroundStyle(SBTheme.inkSecondary)
                        }
                    }
                    Spacer()
                }
                if let info = updater.latestInfo,
                   let notes = info.release.body?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !notes.isEmpty {
                    releaseNotesBox(notes)
                }
            }
            .padding(16)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(SBTheme.wash))

        case .downloading(let progress, let received, let total):
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("Downloading \(updater.latestInfo?.displayVersion ?? "update")…")
                        .font(.system(size: 13.5, weight: .semibold))
                        .foregroundStyle(SBTheme.ink)
                    Spacer()
                    Text(downloadProgressLabel(received: received, total: total))
                        .font(SBFont.small.monospacedDigit())
                        .foregroundStyle(SBTheme.inkSecondary)
                }
                if total > 0 {
                    ProgressView(value: progress)
                        .progressViewStyle(.linear)
                } else {
                    ProgressView()
                        .progressViewStyle(.linear)
                }
            }
            .padding(16)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(SBTheme.wash))

        case .verifying, .staging, .installing:
            let stepText: String = {
                switch updater.phase {
                case .verifying: return "Verifying SHA-256 checksum and code signature…"
                case .staging: return "Extracting SessionsBridge.app…"
                case .installing: return "Installing and relaunching Sessions Bridge…"
                default: return "Working…"
                }
            }()
            HStack(spacing: 12) {
                ProgressView().controlSize(.small)
                Text(stepText)
                    .font(SBFont.label)
                    .foregroundStyle(SBTheme.ink)
                Spacer()
            }
            .padding(16)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(SBTheme.wash))

        case .failed(let message):
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(SBTheme.failure)
                    Text("Update failed")
                        .font(.system(size: 13.5, weight: .semibold))
                        .foregroundStyle(SBTheme.ink)
                }
                Text(message)
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.inkSecondary)
                    .textSelection(.enabled)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(16)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(SBTheme.wash))
        }
    }

    private func releaseDetailCard(info: UpdateReleaseInfo, isUpdate: Bool) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .firstTextBaseline) {
                HStack(spacing: 8) {
                    Text(isUpdate ? "Update available: \(info.displayVersion)" : info.displayVersion)
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(SBTheme.ink)
                    if let asset = info.asset {
                        Text(byteFormatter.string(fromByteCount: Int64(asset.size)))
                            .font(SBFont.small)
                            .foregroundStyle(SBTheme.inkSecondary)
                    }
                }
                Spacer()
                if let pub = info.release.published_at {
                    Text(SBFormat.relative(pub))
                        .font(SBFont.small)
                        .foregroundStyle(SBTheme.inkTertiary)
                }
            }

            if let title = info.release.name?.trimmingCharacters(in: .whitespacesAndNewlines),
               !title.isEmpty, title != info.displayVersion {
                Text(title)
                    .font(SBFont.label)
                    .foregroundStyle(SBTheme.inkSecondary)
            }

            if let notes = info.release.body?.trimmingCharacters(in: .whitespacesAndNewlines), !notes.isEmpty {
                releaseNotesBox(notes)
            }

            if info.asset == nil {
                Text("No macOS .dmg or .zip asset is attached to this release yet.")
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.warning)
            }
        }
        .padding(16)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(SBTheme.wash))
    }

    private func releaseNotesBox(_ notes: String) -> some View {
        ScrollView {
            Text(notes)
                .font(SBFont.small)
                .foregroundStyle(SBTheme.inkSecondary)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(maxHeight: 160)
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(SBTheme.code))
    }

    @ViewBuilder
    private var footerButtons: some View {
        HStack(spacing: 8) {
            if !updater.phase.isBusy {
                Button("Check Again") {
                    Task { await updater.checkForUpdates(silent: false) }
                }
                .buttonStyle(SBButtonStyle(kind: .quiet, large: true))
            }

            Spacer()

            switch updater.phase {
            case .downloading:
                Button("Cancel") { updater.cancelActiveUpdate() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))

            case .checking, .verifying, .staging, .installing:
                Button("Close") { onClose() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))
                    .disabled(true)

            case .available:
                Button("Later") { onClose() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))
                if let info = updater.latestInfo, info.asset != nil {
                    Button("Download & Relaunch") {
                        Task { await updater.downloadAndInstall(info: info) }
                    }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                } else {
                    Button("Open Releases") {
                        NSWorkspace.shared.open(updater.releasesPageURL)
                    }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))
                }

            case .upToDate:
                if let info = updater.latestInfo, info.asset != nil {
                    Button("Reinstall \(info.displayVersion)") {
                        Task { await updater.downloadAndInstall(info: info) }
                    }
                    .buttonStyle(SBButtonStyle(large: true))
                }
                Button("Done") { onClose() }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(SBButtonStyle(kind: .primary, large: true))

            case .failed:
                Button("Close") { onClose() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))
                Button("Try Again") {
                    Task { await updater.checkForUpdates(silent: false) }
                }
                .keyboardShortcut(.defaultAction)
                .buttonStyle(SBButtonStyle(kind: .primary, large: true))

            case .idle:
                Button("Done") { onClose() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(SBButtonStyle(large: true))
            }
        }
    }

    private func downloadProgressLabel(received: Int64, total: Int64) -> String {
        let got = byteFormatter.string(fromByteCount: received)
        if total > 0 {
            let expected = byteFormatter.string(fromByteCount: total)
            let pct = Int((Double(received) / Double(total) * 100).rounded())
            return "\(got) / \(expected) (\(pct)%)"
        }
        return got
    }
}
