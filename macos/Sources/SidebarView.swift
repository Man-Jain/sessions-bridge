import SwiftUI

struct SidebarView: View {
    @ObservedObject var vm: BridgeViewModel
    @ObservedObject private var updater = AppUpdater.shared
    @Namespace private var namespace

    private var archiveURL: URL? {
        if case .exportedFolder(let url) = vm.selection { return url }
        return nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Clears the traffic lights
            HStack {
                Spacer()
                IconButton(icon: "arrow.clockwise", label: "Refresh (⌘R)", spinning: vm.isRefreshing) {
                    Task { await vm.refreshAll() }
                }
            }
            .padding(.horizontal, 10)
            .frame(height: 48)

            ScrollView {
                VStack(alignment: .leading, spacing: 1) {
                    SourceRow(
                        title: "All sessions", harness: nil, icon: "tray.full",
                        count: vm.harnesses.isEmpty ? nil : vm.totalSessionCount,
                        isInstalled: true, isSelected: vm.selection == .allHarnesses, namespace: namespace
                    ) { choose(.allHarnesses) }

                    ShareBar(harnesses: vm.harnesses)
                        .padding(.horizontal, 10)
                        .padding(.top, 8)
                        .padding(.bottom, 14)

                    ForEach(vm.harnesses) { h in
                        SourceRow(
                            title: h.shortName, harness: h.name, icon: h.iconName,
                            count: h.session_count,
                            isInstalled: h.installed, isSelected: vm.selection == .harness(h.name), namespace: namespace
                        ) { choose(.harness(h.name)) }
                    }

                    if let url = archiveURL {
                        SourceRow(
                            title: url.lastPathComponent, harness: nil, icon: "folder",
                            count: vm.isLoadingSessions ? nil : vm.sessions.count,
                            isInstalled: true, isSelected: true, namespace: namespace
                        ) {}
                        .padding(.top, 14)
                    }
                }
                .padding(.horizontal, 10)
            }

            VStack(alignment: .leading, spacing: 6) {
                Button { vm.pickExportedFolder() } label: {
                    Label("Open exported folder…", systemImage: "folder")
                }
                .buttonStyle(SBButtonStyle(kind: .quiet))
                .help("Browse sessions you exported earlier (⌘O)")

                SidebarUpdateButton(updater: updater) {
                    vm.showUpdateSheet = true
                    if !updater.phase.isBusy && !updater.hasUpdateAvailable {
                        Task { await updater.checkForUpdates(silent: false) }
                    }
                }
            }
            .padding(10)
        }
        .background(SBTheme.sidebar)
    }

    private func choose(_ selection: SidebarSelection) {
        withAnimation(SBMotion.move) { vm.select(selection) }
    }
}

/// How your sessions are spread across harnesses, in one line.
private struct ShareBar: View {
    let harnesses: [HarnessInfo]

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Local private var grown = false

    private var filled: [HarnessInfo] { harnesses.filter { ($0.session_count ?? 0) > 0 } }

    var body: some View {
        GeometryReader { geo in
            let total = max(1, filled.reduce(0) { $0 + ($1.session_count ?? 0) })
            let gaps = CGFloat(max(0, filled.count - 1)) * 2
            // Small sources keep a visible sliver, so scale the rest to fit.
            let raw = filled.map { max(4, (geo.size.width - gaps) * CGFloat($0.session_count ?? 0) / CGFloat(total)) }
            let scale = (geo.size.width - gaps) / max(1, raw.reduce(0, +))
            HStack(spacing: 2) {
                ForEach(Array(filled.enumerated()), id: \.element.id) { i, h in
                    Rectangle()
                        .fill(HarnessInfo.accentColor(for: h.name))
                        .frame(width: raw[i] * scale * (grown ? 1 : 0.02))
                        .animation(reduceMotion ? nil : .spring(response: 0.7, dampingFraction: 0.9).delay(Double(i) * 0.05), value: grown)
                        .help("\(h.shortName): \(h.session_count ?? 0)")
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 2.5))
        }
        .frame(height: 5)
        .onChange(of: harnesses.isEmpty, initial: true) { _, empty in grown = !empty }
        .accessibilityHidden(true)
    }
}

private struct SourceRow: View {
    let title: String
    let harness: String?
    let icon: String
    let count: Int?
    let isInstalled: Bool
    let isSelected: Bool
    let namespace: Namespace.ID
    let action: () -> Void

    @Local private var hovering = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 9) {
                Image(systemName: icon)
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(harness.map { HarnessInfo.accentColor(for: $0) } ?? SBTheme.inkSecondary)
                    .frame(width: 18)
                Text(title)
                    .font(.system(size: 13, weight: isSelected ? .semibold : .regular))
                    .foregroundStyle(SBTheme.ink)
                    .lineLimit(1)
                Spacer(minLength: 6)
                if let count {
                    Text("\(count)")
                        .font(.system(size: 12).monospacedDigit())
                        .foregroundStyle(isSelected ? SBTheme.ink : SBTheme.inkTertiary)
                        .contentTransition(.numericText())
                } else if !isInstalled {
                    Text("Not found")
                        .font(SBFont.small)
                        .foregroundStyle(SBTheme.inkTertiary)
                }
            }
            .opacity(isInstalled ? 1 : 0.6)
            .padding(.horizontal, 10)
            .frame(height: 32)
            .background {
                if isSelected {
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .fill(SBTheme.washStrong)
                        .matchedGeometryEffect(id: "source", in: namespace)
                } else if hovering {
                    RoundedRectangle(cornerRadius: 7, style: .continuous).fill(SBTheme.wash)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}

private struct SidebarUpdateButton: View {
    @ObservedObject var updater: AppUpdater
    let action: () -> Void

    @Local private var hovering = false

    private var labelText: String {
        if updater.hasUpdateAvailable, let info = updater.latestInfo {
            return "Update \(info.displayVersion)"
        }
        switch updater.phase {
        case .checking: return "Checking…"
        case .downloading(let progress, _, _): return "Downloading \(Int((progress * 100).rounded()))%"
        case .verifying, .staging, .installing: return "Updating…"
        default: return "Check updates"
        }
    }

    var body: some View {
        let hasUpdate = updater.hasUpdateAvailable
        Button(action: action) {
            HStack(spacing: 6) {
                if hasUpdate {
                    Circle()
                        .fill(SBTheme.accent)
                        .frame(width: 6, height: 6)
                } else {
                    Image(systemName: "arrow.down.circle")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(SBTheme.inkTertiary)
                }
                Text(labelText)
                    .font(.system(size: 11.5, weight: hasUpdate ? .semibold : .medium))
                    .foregroundStyle(hasUpdate ? SBTheme.accentText : SBTheme.inkSecondary)
                    .lineLimit(1)
                Spacer(minLength: 4)
                Text("v\(updater.currentVersionString)")
                    .font(.system(size: 11).monospacedDigit())
                    .foregroundStyle(SBTheme.inkTertiary)
            }
            .padding(.horizontal, 10)
            .frame(height: 26)
            .background {
                RoundedRectangle(cornerRadius: 7, style: .continuous)
                    .fill(hasUpdate ? SBTheme.accentWash : (hovering ? SBTheme.wash : .clear))
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help(hasUpdate ? "Download and install the latest release from GitHub" : "Check GitHub Releases for app updates")
    }
}
