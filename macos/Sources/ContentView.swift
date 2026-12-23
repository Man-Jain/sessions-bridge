import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

@MainActor
final class BridgeViewModel: ObservableObject {
    @Published var harnesses: [HarnessInfo] = []
    @Published var sessions: [SessionSummary] = []
    @Published var selection: SidebarSelection = .allHarnesses
    @Published var activeSession: SessionSummary?
    @Published var sessionDetail: SessionDetail?
    @Published var checkedSessionIDs: Set<String> = []

    @Published var searchText: String = ""
    @Published var limit: Int = 100
    @Published var includeTools: Bool = true
    @Published var includeReasoning: Bool = true
    @Published var includeDeveloper: Bool = false

    @Published var isLoadingHarnesses: Bool = false
    @Published var isLoadingSessions: Bool = false
    @Published var isLoadingDetail: Bool = false
    @Published var errorMessage: String?
    @Published var statusBanner: String?

    @Published var showExportSheet: Bool = false
    @Published var showMigrateSheet: Bool = false
    @Published var feedWidth: CGFloat = 336

    private var toastTask: Task<Void, Never>?

    var filteredSessions: [SessionSummary] {
        let q = searchText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !q.isEmpty else { return sessions }
        return sessions.filter {
            $0.title.lowercased().contains(q)
                || $0.session_id.lowercased().contains(q)
                || $0.cwd.lowercased().contains(q)
                || $0.harness.lowercased().contains(q)
                || ($0.model?.lowercased().contains(q) ?? false)
        }
    }

    var totalSessionCount: Int {
        harnesses.reduce(0) { $0 + ($1.session_count ?? 0) }
    }

    var activeHarnessCount: Int {
        harnesses.filter(\.installed).count
    }

    var targetSessionIDsForAction: [String] {
        if !checkedSessionIDs.isEmpty {
            return sessions
                .filter { checkedSessionIDs.contains($0.id) }
                .map(\.session_id)
        }
        if let active = activeSession {
            return [active.session_id]
        }
        return []
    }

    var targetSessionsForAction: [SessionSummary] {
        if !checkedSessionIDs.isEmpty {
            return sessions.filter { checkedSessionIDs.contains($0.id) }
        }
        if let active = activeSession {
            return [active]
        }
        return []
    }

    var targetSessionsCount: Int {
        targetSessionIDsForAction.count
    }

    func showToast(_ message: String) {
        toastTask?.cancel()
        withAnimation(.spring(response: 0.28, dampingFraction: 0.85)) {
            statusBanner = message
        }
        toastTask = Task {
            try? await Task.sleep(nanoseconds: 2_400_000_000)
            guard !Task.isCancelled else { return }
            withAnimation(.easeOut(duration: 0.2)) {
                statusBanner = nil
            }
        }
    }

    func refreshAll() async {
        await loadHarnesses()
        await loadSessions()
    }

    func loadHarnesses() async {
        isLoadingHarnesses = true
        defer { isLoadingHarnesses = false }
        do {
            harnesses = try await BridgeRunner.shared.detectHarnesses()
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func loadSessions() async {
        isLoadingSessions = true
        errorMessage = nil
        defer { isLoadingSessions = false }
        do {
            let loaded = try await BridgeRunner.shared.listSessions(
                from: selection,
                limit: limit > 0 ? limit : nil
            )
            sessions = loaded
            if let current = activeSession,
               let match = loaded.first(where: { $0.id == current.id }) {
                activeSession = match
            } else {
                activeSession = loaded.first
            }
            if let active = activeSession {
                await loadDetail(for: active)
            } else {
                sessionDetail = nil
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func loadDetail(for summary: SessionSummary) async {
        isLoadingDetail = true
        defer { isLoadingDetail = false }
        let exportedURL: URL?
        if case .exportedFolder(let url) = selection {
            exportedURL = url
        } else {
            exportedURL = nil
        }
        do {
            sessionDetail = try await BridgeRunner.shared.loadSessionDetail(
                summary: summary,
                exportedFolder: exportedURL,
                includeTools: includeTools,
                includeReasoning: includeReasoning,
                includeDeveloper: includeDeveloper
            )
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func toggleCheck(_ summary: SessionSummary) {
        if checkedSessionIDs.contains(summary.id) {
            checkedSessionIDs.remove(summary.id)
        } else {
            checkedSessionIDs.insert(summary.id)
        }
    }

    func selectAllFiltered() {
        for s in filteredSessions {
            checkedSessionIDs.insert(s.id)
        }
    }

    func clearSelection() {
        checkedSessionIDs.removeAll()
    }

    func pickExportedFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.message = "Choose an exported sessions folder or .md / .txt / .json transcript"
        if panel.runModal() == .OK, let url = panel.url {
            selection = .exportedFolder(url)
            checkedSessionIDs.removeAll()
            Task { await loadSessions() }
        }
    }
}

struct ContentView: View {
    @StateObject private var vm = BridgeViewModel()
    @FocusState private var searchFocused: Bool

    var body: some View {
        HStack(spacing: 0) {
            SidebarView(vm: vm)
                .frame(width: 234)

            Rectangle()
                .fill(SBTheme.hairline)
                .frame(width: 1)

            SessionFeedView(vm: vm, searchFocused: $searchFocused)
                .frame(width: vm.feedWidth)

            PaneDragHandle(width: $vm.feedWidth, minWidth: 280, maxWidth: 460)

            DetailPaneView(vm: vm)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(SBTheme.canvas)
        .ignoresSafeArea(.all, edges: .top)
        .overlay(alignment: .bottom) {
            if let banner = vm.statusBanner {
                ToastBanner(text: banner) {
                    withAnimation(.easeOut(duration: 0.15)) {
                        vm.statusBanner = nil
                    }
                }
                .padding(.bottom, 20)
                .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        // Hidden keyboard-shortcut triggers
        .background {
            Group {
                Button("") { searchFocused = true }
                    .keyboardShortcut("f", modifiers: .command)
                Button("") { searchFocused = true }
                    .keyboardShortcut("k", modifiers: .command)
                Button("") { Task { await vm.refreshAll() } }
                    .keyboardShortcut("r", modifiers: .command)
                Button("") {
                    if vm.targetSessionsCount > 0 { vm.showExportSheet = true }
                }
                .keyboardShortcut("e", modifiers: .command)
                Button("") {
                    if vm.targetSessionsCount > 0 { vm.showMigrateSheet = true }
                }
                .keyboardShortcut("m", modifiers: .command)
            }
            .frame(width: 0, height: 0)
            .opacity(0)
        }
        .task {
            await vm.refreshAll()
        }
        .sheet(isPresented: $vm.showExportSheet) {
            ExportSheet(vm: vm) { vm.showExportSheet = false }
        }
        .sheet(isPresented: $vm.showMigrateSheet) {
            MigrateSheet(vm: vm) { vm.showMigrateSheet = false }
        }
        .alert("Sessions Bridge", isPresented: Binding(
            get: { vm.errorMessage != nil },
            set: { if !$0 { vm.errorMessage = nil } }
        )) {
            Button("OK", role: .cancel) { vm.errorMessage = nil }
        } message: {
            Text(vm.errorMessage ?? "")
        }
    }
}

final class DragWidthTracker: ObservableObject {
    @Published var dragStartWidth: CGFloat?
}

struct PaneDragHandle: View {
    @Binding var width: CGFloat
    let minWidth: CGFloat
    let maxWidth: CGFloat

    @StateObject private var dragState = DragWidthTracker()
    @StateObject private var hover = HoverTracker()

    var body: some View {
        ZStack {
            Rectangle()
                .fill(hover.isHovered || dragState.dragStartWidth != nil ? SBTheme.accent.opacity(0.45) : SBTheme.hairline)
                .frame(width: hover.isHovered || dragState.dragStartWidth != nil ? 2 : 1)
        }
        .frame(width: 6)
        .contentShape(Rectangle())
        .onHover { inside in
            hover.isHovered = inside
            if inside {
                NSCursor.resizeLeftRight.set()
            } else if dragState.dragStartWidth == nil {
                NSCursor.arrow.set()
            }
        }
        .gesture(
            DragGesture(minimumDistance: 1)
                .onChanged { value in
                    if dragState.dragStartWidth == nil {
                        dragState.dragStartWidth = width
                    }
                    let base = dragState.dragStartWidth ?? width
                    let next = min(maxWidth, max(minWidth, base + value.translation.width))
                    width = next
                }
                .onEnded { _ in
                    dragState.dragStartWidth = nil
                    if !hover.isHovered {
                        NSCursor.arrow.set()
                    }
                }
        )
    }
}

struct ToastBanner: View {
    let text: String
    let onDismiss: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "checkmark.circle.fill")
                .font(.system(size: 13))
                .foregroundStyle(.green)
            Text(text)
                .font(.system(size: 12, weight: .medium))
            Button(action: onDismiss) {
                Image(systemName: "xmark")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
        .background(
            Capsule(style: .continuous)
                .fill(.ultraThickMaterial)
        )
        .overlay(
            Capsule(style: .continuous)
                .strokeBorder(SBTheme.strongHairline, lineWidth: 0.8)
        )
        .shadow(color: Color.black.opacity(0.24), radius: 14, y: 6)
    }
}

// MARK: - Sidebar

struct SidebarView: View {
    @ObservedObject var vm: BridgeViewModel

    var body: some View {
        VStack(spacing: 0) {
            // Top bar reserving native traffic lights on the left
            HStack {
                Spacer()
                Button {
                    Task { await vm.refreshAll() }
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .rotationEffect(.degrees(vm.isLoadingHarnesses || vm.isLoadingSessions ? 360 : 0))
                        .animation(
                            vm.isLoadingHarnesses || vm.isLoadingSessions
                                ? .linear(duration: 0.9).repeatForever(autoreverses: false)
                                : .default,
                            value: vm.isLoadingHarnesses || vm.isLoadingSessions
                        )
                        .frame(width: 26, height: 26)
                        .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(SBTheme.subtleFill))
                }
                .buttonStyle(.plain)
                .help("Refresh harnesses and sessions (⌘R)")
            }
            .padding(.horizontal, 12)
            .padding(.top, 11)
            .padding(.bottom, 8)
            .frame(height: 44)

            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    // Compact Brand Emblem
                    HStack(spacing: 10) {
                        ZStack {
                            RoundedRectangle(cornerRadius: 9, style: .continuous)
                                .fill(SBTheme.brandGradient)
                                .frame(width: 30, height: 30)
                                .shadow(color: SBTheme.accent.opacity(0.32), radius: 6, y: 2)
                            Image(systemName: "point.3.connected.trianglepath.dotted")
                                .font(.system(size: 14, weight: .semibold))
                                .foregroundStyle(.white)
                        }
                        VStack(alignment: .leading, spacing: 1) {
                            Text("Sessions Bridge")
                                .font(.system(size: 13, weight: .bold))
                                .tracking(-0.2)
                            HStack(spacing: 5) {
                                Circle()
                                    .fill(Color.green)
                                    .frame(width: 5.5, height: 5.5)
                                Text("\(vm.activeHarnessCount) connected")
                                    .font(.system(size: 10.5, weight: .medium))
                                    .foregroundStyle(.secondary)
                            }
                        }
                        Spacer()
                    }
                    .padding(.horizontal, 4)

                    // Sources section
                    VStack(alignment: .leading, spacing: 3) {
                        SidebarSectionHeader(title: "WORKSPACES & HARNESSES")

                        SidebarNavRow(
                            title: "All Sessions",
                            icon: "square.grid.2x2.fill",
                            accent: SBTheme.accent,
                            count: vm.totalSessionCount,
                            isInstalled: true,
                            isSelected: vm.selection == .allHarnesses
                        ) {
                            vm.selection = .allHarnesses
                            vm.checkedSessionIDs.removeAll()
                            Task { await vm.loadSessions() }
                        }

                        ForEach(vm.harnesses) { h in
                            SidebarNavRow(
                                title: h.shortName,
                                icon: h.iconName,
                                accent: HarnessInfo.accentColor(for: h.name),
                                count: h.session_count,
                                isInstalled: h.installed,
                                isSelected: vm.selection == .harness(h.name)
                            ) {
                                vm.selection = .harness(h.name)
                                vm.checkedSessionIDs.removeAll()
                                Task { await vm.loadSessions() }
                            }
                        }
                    }

                    // External archives
                    VStack(alignment: .leading, spacing: 5) {
                        SidebarSectionHeader(title: "ARCHIVES")

                        if case .exportedFolder(let url) = vm.selection {
                            SidebarNavRow(
                                title: url.lastPathComponent,
                                icon: "folder.fill",
                                accent: .orange,
                                count: vm.sessions.count,
                                isInstalled: true,
                                isSelected: true
                            ) {}
                        }

                        Button {
                            vm.pickExportedFolder()
                        } label: {
                            HStack(spacing: 8) {
                                Image(systemName: "folder.badge.plus")
                                    .font(.system(size: 12))
                                    .foregroundStyle(.secondary)
                                    .frame(width: 18)
                                Text("Open Export Folder…")
                                    .font(.system(size: 12, weight: .medium))
                                    .foregroundStyle(.primary.opacity(0.85))
                                Spacer()
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 7)
                            .background(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .fill(SBTheme.subtleFill)
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .strokeBorder(SBTheme.hairline, lineWidth: 0.75)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.top, 4)
                .padding(.bottom, 12)
            }

            // Bottom subtle status bar
            HStack(spacing: 6) {
                Text("v0.1.10")
                    .font(.system(size: 10, weight: .semibold, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
                Text("⌘F Search  ·  ⌘M Migrate")
                    .font(.system(size: 10))
                    .foregroundStyle(.tertiary)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .overlay(alignment: .top) {
                Rectangle().fill(SBTheme.hairline).frame(height: 1)
            }
        }
        .background(VisualEffectBlur(material: .sidebar, blendingMode: .behindWindow))
    }
}

struct SidebarSectionHeader: View {
    let title: String

    var body: some View {
        Text(title)
            .font(.system(size: 10, weight: .bold))
            .tracking(0.6)
            .foregroundStyle(.tertiary)
            .padding(.horizontal, 8)
            .padding(.bottom, 3)
    }
}

struct SidebarNavRow: View {
    let title: String
    let icon: String
    let accent: Color
    let count: Int?
    let isInstalled: Bool
    let isSelected: Bool
    let action: () -> Void

    @StateObject private var hover = HoverTracker()

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                ZStack {
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(isSelected ? accent.opacity(0.22) : SBTheme.subtleFill)
                        .frame(width: 22, height: 22)
                    Image(systemName: icon)
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(isSelected ? accent : (isInstalled ? accent.opacity(0.85) : .secondary.opacity(0.5)))
                }

                Text(title)
                    .font(.system(size: 12.5, weight: isSelected ? .semibold : .medium))
                    .foregroundStyle(isInstalled ? .primary : .secondary)
                    .lineLimit(1)

                Spacer()

                if let count {
                    Text("\(count)")
                        .font(.system(size: 10.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(isSelected ? accent : .secondary)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(
                            Capsule(style: .continuous)
                                .fill(isSelected ? accent.opacity(0.15) : SBTheme.subtleFill)
                        )
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 5.5)
            .background(
                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .fill(
                            isSelected
                                ? SBTheme.elevatedSurface
                                : (hover.isHovered ? SBTheme.hoverFill : Color.clear)
                        )
                    if isSelected {
                        RoundedRectangle(cornerRadius: 2)
                            .fill(accent)
                            .frame(width: 3, height: 14)
                            .padding(.leading, 2)
                    }
                }
            )
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(isSelected ? accent.opacity(0.32) : Color.clear, lineWidth: 0.75)
            )
            .contentShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { hover.isHovered = $0 }
    }
}

// MARK: - Session Feed

struct SessionFeedView: View {
    @ObservedObject var vm: BridgeViewModel
    var searchFocused: FocusState<Bool>.Binding

    private var feedTitle: String {
        switch vm.selection {
        case .allHarnesses: return "All Sessions"
        case .harness(let h):
            return vm.harnesses.first(where: { $0.name == h })?.shortName ?? h.capitalized
        case .exportedFolder(let url): return url.lastPathComponent
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            // Aligned 44pt header strip + Search bar + Batch Bar
            VStack(spacing: 10) {
                HStack(alignment: .center) {
                    Text(feedTitle)
                        .font(.system(size: 13.5, weight: .bold))
                        .tracking(-0.2)
                    Spacer()
                    Picker("Limit", selection: $vm.limit) {
                        Text("50").tag(50)
                        Text("100").tag(100)
                        Text("250").tag(250)
                        Text("All").tag(0)
                    }
                    .pickerStyle(.menu)
                    .controlSize(.small)
                    .labelsHidden()
                    .onChange(of: vm.limit) { _, _ in
                        Task { await vm.loadSessions() }
                    }
                }
                .padding(.top, 4)

                // Command-palette style search bar
                HStack(spacing: 7) {
                    Image(systemName: "magnifyingglass")
                        .foregroundStyle(.secondary)
                        .font(.system(size: 12, weight: .medium))
                    TextField("Search title, repo, model, or ID…", text: $vm.searchText)
                        .textFieldStyle(.plain)
                        .font(.system(size: 12))
                        .focused(searchFocused)

                    if !vm.searchText.isEmpty {
                        Button {
                            vm.searchText = ""
                        } label: {
                            Image(systemName: "xmark.circle.fill")
                                .font(.system(size: 12))
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                    } else {
                        Text("⌘F")
                            .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
                            .foregroundStyle(.tertiary)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 2)
                            .background(RoundedRectangle(cornerRadius: 4).fill(SBTheme.subtleFill))
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .fill(SBTheme.cardSurface)
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .strokeBorder(
                            searchFocused.wrappedValue ? SBTheme.accent.opacity(0.6) : SBTheme.hairline,
                            lineWidth: searchFocused.wrappedValue ? 1.2 : 0.75
                        )
                )

                // Selection & Count Micro-bar
                HStack(spacing: 8) {
                    if vm.checkedSessionIDs.isEmpty {
                        Text("\(vm.filteredSessions.count) threads")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(.secondary)
                        Spacer()
                        if !vm.filteredSessions.isEmpty {
                            Button("Select All") {
                                withAnimation(.easeOut(duration: 0.12)) {
                                    vm.selectAllFiltered()
                                }
                            }
                            .buttonStyle(.plain)
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(SBTheme.accent)
                        }
                    } else {
                        HStack(spacing: 6) {
                            Text("\(vm.checkedSessionIDs.count) selected")
                                .font(.system(size: 11, weight: .bold))
                                .foregroundStyle(SBTheme.accent)
                            Button("Clear") {
                                withAnimation(.easeOut(duration: 0.12)) {
                                    vm.clearSelection()
                                }
                            }
                            .buttonStyle(.plain)
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button("Export") { vm.showExportSheet = true }
                            .buttonStyle(.plain)
                            .font(.system(size: 10.5, weight: .semibold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(Capsule().fill(SBTheme.subtleFill))
                        Button("Migrate →") { vm.showMigrateSheet = true }
                            .buttonStyle(.plain)
                            .font(.system(size: 10.5, weight: .bold))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(Capsule().fill(SBTheme.brandGradient))
                    }
                }
                .padding(.horizontal, 2)
            }
            .padding(.horizontal, 12)
            .padding(.top, 10)
            .padding(.bottom, 10)

            Rectangle().fill(SBTheme.hairline).frame(height: 1)

            if vm.isLoadingSessions {
                VStack(spacing: 12) {
                    Spacer()
                    ProgressView().controlSize(.regular)
                    Text("Indexing sessions…")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(.secondary)
                    Spacer()
                }
            } else if vm.filteredSessions.isEmpty {
                VStack(spacing: 10) {
                    Spacer()
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 24))
                        .foregroundStyle(.tertiary)
                    Text("No matching sessions")
                        .font(.system(size: 13, weight: .semibold))
                    Text("Try a different harness filter or clear your search query.")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                    Spacer()
                }
                .padding(24)
            } else {
                ScrollView {
                    LazyVStack(spacing: 6) {
                        ForEach(vm.filteredSessions) { item in
                            SessionCardRow(
                                item: item,
                                isActive: vm.activeSession?.id == item.id,
                                isChecked: vm.checkedSessionIDs.contains(item.id),
                                anyChecked: !vm.checkedSessionIDs.isEmpty,
                                onSelect: {
                                    vm.activeSession = item
                                    Task { await vm.loadDetail(for: item) }
                                },
                                onToggleCheck: {
                                    withAnimation(.easeOut(duration: 0.12)) {
                                        vm.toggleCheck(item)
                                    }
                                }
                            )
                        }
                    }
                    .padding(10)
                }
            }
        }
        .background(SBTheme.feedBackground)
    }
}

struct SessionCardRow: View {
    let item: SessionSummary
    let isActive: Bool
    let isChecked: Bool
    let anyChecked: Bool
    let onSelect: () -> Void
    let onToggleCheck: () -> Void

    @StateObject private var hover = HoverTracker()

    var body: some View {
        let accent = HarnessInfo.accentColor(for: item.harness)
        let showCheck = isChecked || hover.isHovered || anyChecked

        HStack(alignment: .top, spacing: 8) {
            if showCheck {
                Button(action: onToggleCheck) {
                    Image(systemName: isChecked ? "checkmark.circle.fill" : "circle")
                        .font(.system(size: 14, weight: .medium))
                        .foregroundStyle(isChecked ? SBTheme.accent : Color.secondary.opacity(0.55))
                        .padding(.top, 2)
                }
                .buttonStyle(.plain)
                .transition(.opacity)
            }

            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 6) {
                    HStack(spacing: 4) {
                        Circle()
                            .fill(accent)
                            .frame(width: 6, height: 6)
                        Text(item.harnessDisplayName)
                            .font(.system(size: 10, weight: .bold))
                            .foregroundStyle(accent)
                    }
                    .padding(.horizontal, 6.5)
                    .padding(.vertical, 2.5)
                    .background(Capsule(style: .continuous).fill(accent.opacity(0.13)))

                    Spacer()

                    Text(item.shortDate)
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(.secondary)
                }

                Text(item.title)
                    .font(.system(size: 12.5, weight: isActive ? .semibold : .medium))
                    .foregroundStyle(.primary)
                    .lineLimit(2)
                    .multilineTextAlignment(.leading)

                HStack(spacing: 8) {
                    HStack(spacing: 4) {
                        Image(systemName: "folder")
                            .font(.system(size: 9.5))
                        Text(item.workspaceName)
                            .lineLimit(1)
                    }
                    .font(.system(size: 10.5))
                    .foregroundStyle(.secondary)

                    Spacer()

                    if let model = item.model, !model.isEmpty {
                        Text(model)
                            .font(.system(size: 9.5, design: .monospaced))
                            .foregroundStyle(.tertiary)
                            .lineLimit(1)
                            .frame(maxWidth: 96, alignment: .trailing)
                    }

                    Text("\(item.messages)")
                        .font(.system(size: 10, weight: .semibold).monospacedDigit())
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 5.5)
                        .padding(.vertical, 1.5)
                        .background(Capsule().fill(SBTheme.subtleFill))
                }
            }
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 9.5)
        .background(
            ZStack(alignment: .leading) {
                RoundedRectangle(cornerRadius: 11, style: .continuous)
                    .fill(
                        isActive
                            ? SBTheme.elevatedSurface
                            : (hover.isHovered ? SBTheme.cardSurface : SBTheme.cardSurface.opacity(0.55))
                    )
                if isActive {
                    RoundedRectangle(cornerRadius: 2)
                        .fill(accent)
                        .frame(width: 3, height: 22)
                        .padding(.leading, 2)
                }
            }
        )
        .overlay(
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder(
                    isChecked
                        ? SBTheme.accent.opacity(0.5)
                        : (isActive ? accent.opacity(0.45) : SBTheme.hairline),
                    lineWidth: isActive || isChecked ? 1.0 : 0.75
                )
        )
        .contentShape(RoundedRectangle(cornerRadius: 11, style: .continuous))
        .onTapGesture(perform: onSelect)
        .onHover { hover.isHovered = $0 }
    }
}

// MARK: - Detail Studio Pane

struct DetailPaneView: View {
    @ObservedObject var vm: BridgeViewModel
    @StateObject private var copyMD = CopyFeedbackTracker()
    @StateObject private var copyID = CopyFeedbackTracker()

    var body: some View {
        if let active = vm.activeSession {
            let accent = HarnessInfo.accentColor(for: active.harness)
            VStack(spacing: 0) {
                // Studio Header Bar
                VStack(alignment: .leading, spacing: 11) {
                    HStack(alignment: .top, spacing: 12) {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(active.title)
                                .font(.system(size: 16.5, weight: .bold))
                                .tracking(-0.3)
                                .lineLimit(2)
                                .textSelection(.enabled)

                            HStack(spacing: 7) {
                                HStack(spacing: 5) {
                                    Image(systemName: HarnessInfo.iconName(for: active.harness))
                                        .font(.system(size: 10, weight: .semibold))
                                    Text(active.harnessDisplayName)
                                        .font(.system(size: 11, weight: .bold))
                                }
                                .padding(.horizontal, 8.5)
                                .padding(.vertical, 3.5)
                                .background(Capsule(style: .continuous).fill(accent.opacity(0.15)))
                                .foregroundStyle(accent)

                                if let model = active.model, !model.isEmpty {
                                    MetadataChip(icon: "cpu", text: model)
                                }

                                if !active.cwd.isEmpty {
                                    Button {
                                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: active.cwd)
                                    } label: {
                                        MetadataChip(icon: "folder", text: active.workspaceName)
                                    }
                                    .buttonStyle(.plain)
                                    .help("Reveal \(active.cwd) in Finder")
                                }

                                MetadataChip(icon: "clock", text: active.shortDate)
                            }
                        }

                        Spacer(minLength: 10)

                        // Primary Studio Action Cluster
                        HStack(spacing: 7) {
                            if let detail = vm.sessionDetail {
                                Button {
                                    copyMD.trigger(detail.toMarkdown())
                                    vm.showToast("Markdown transcript copied")
                                } label: {
                                    Label(copyMD.copied ? "Copied" : "Copy MD", systemImage: copyMD.copied ? "checkmark" : "doc.on.doc")
                                        .font(.system(size: 11.5, weight: .semibold))
                                        .foregroundStyle(copyMD.copied ? Color.green : .primary)
                                        .padding(.horizontal, 10)
                                        .padding(.vertical, 6.5)
                                        .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.cardSurface))
                                        .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.75))
                                }
                                .buttonStyle(.plain)
                            }

                            Button {
                                vm.showExportSheet = true
                            } label: {
                                Label(
                                    vm.targetSessionsCount > 1 ? "Export (\(vm.targetSessionsCount))" : "Export",
                                    systemImage: "square.and.arrow.up"
                                )
                                .font(.system(size: 11.5, weight: .semibold))
                                .padding(.horizontal, 10)
                                .padding(.vertical, 6.5)
                                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.cardSurface))
                                .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(SBTheme.hairline, lineWidth: 0.75))
                            }
                            .buttonStyle(.plain)
                            .help("Export selected session(s) (⌘E)")

                            Button {
                                vm.showMigrateSheet = true
                            } label: {
                                Label(
                                    vm.targetSessionsCount > 1 ? "Migrate (\(vm.targetSessionsCount))" : "Migrate",
                                    systemImage: "arrow.left.arrow.right"
                                )
                                .font(.system(size: 11.5, weight: .bold))
                                .foregroundStyle(.white)
                                .padding(.horizontal, 12)
                                .padding(.vertical, 6.5)
                                .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.brandGradient))
                                .shadow(color: SBTheme.accent.opacity(0.28), radius: 6, y: 2)
                            }
                            .buttonStyle(.plain)
                            .help("Import/migrate to another harness (⌘M)")
                        }
                    }

                    // Slim Filter & Metadata Footer
                    HStack(spacing: 8) {
                        TogglePill(title: "Tools", icon: "wrench.and.screwdriver", isOn: $vm.includeTools)
                        TogglePill(title: "Reasoning", icon: "brain", isOn: $vm.includeReasoning)
                        TogglePill(title: "System", icon: "gearshape", isOn: $vm.includeDeveloper)

                        Spacer()

                        Button {
                            copyID.trigger(active.session_id)
                            vm.showToast("Session ID copied")
                        } label: {
                            HStack(spacing: 5) {
                                Text(active.session_id)
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                                Image(systemName: copyID.copied ? "checkmark" : "doc.on.doc")
                                    .font(.system(size: 9))
                            }
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(copyID.copied ? Color.green : .secondary)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3.5)
                            .background(Capsule().fill(SBTheme.subtleFill))
                        }
                        .buttonStyle(.plain)
                        .frame(maxWidth: 230, alignment: .trailing)
                        .help("Click to copy full Session ID")
                    }
                    .onChange(of: vm.includeTools) { _, _ in
                        Task { await vm.loadDetail(for: active) }
                    }
                    .onChange(of: vm.includeReasoning) { _, _ in
                        Task { await vm.loadDetail(for: active) }
                    }
                    .onChange(of: vm.includeDeveloper) { _, _ in
                        Task { await vm.loadDetail(for: active) }
                    }
                }
                .padding(.horizontal, 20)
                .padding(.top, 14)
                .padding(.bottom, 12)
                .background(SBTheme.feedBackground.opacity(0.85))

                Rectangle().fill(SBTheme.hairline).frame(height: 1)

                // Transcript Canvas with comfortable editorial reading measure
                if vm.isLoadingDetail {
                    VStack(spacing: 12) {
                        Spacer()
                        ProgressView()
                        Text("Loading conversation…")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(.secondary)
                        Spacer()
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if let detail = vm.sessionDetail {
                    ScrollView {
                        LazyVStack(spacing: 14) {
                            ForEach(Array(detail.messages.enumerated()), id: \.offset) { _, msg in
                                MessageCardView(msg: msg, onCopy: {
                                    vm.showToast("Message copied")
                                })
                            }
                        }
                        .frame(maxWidth: 840)
                        .frame(maxWidth: .infinity)
                        .padding(.horizontal, 24)
                        .padding(.vertical, 18)
                    }
                }
            }
            .background(SBTheme.canvas)
        } else {
            // Empty Welcome Canvas
            VStack(spacing: 16) {
                Spacer()
                ZStack {
                    RoundedRectangle(cornerRadius: 22, style: .continuous)
                        .fill(SBTheme.brandGradient.opacity(0.14))
                        .frame(width: 72, height: 72)
                    Image(systemName: "bubble.left.and.text.bubble.right.fill")
                        .font(.system(size: 30))
                        .foregroundStyle(SBTheme.accent)
                }
                Text("Select a Session")
                    .font(.system(size: 18, weight: .bold))
                    .tracking(-0.3)
                Text("Inspect full transcripts, search across workspaces, or migrate conversations cleanly between Codex, Claude Code, Antigravity, T3 Code, Cursor / Grok Build, and OpenCode.")
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 380)
                Spacer()
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(SBTheme.canvas)
        }
    }
}

struct MetadataChip: View {
    let icon: String
    let text: String

    var body: some View {
        HStack(spacing: 4.5) {
            Image(systemName: icon)
                .font(.system(size: 10))
                .foregroundStyle(.tertiary)
            Text(text)
                .font(.system(size: 11, weight: .medium))
                .lineLimit(1)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 3.5)
        .background(
            Capsule(style: .continuous)
                .fill(SBTheme.subtleFill)
        )
        .overlay(
            Capsule(style: .continuous)
                .strokeBorder(SBTheme.hairline, lineWidth: 0.6)
        )
        .foregroundStyle(.secondary)
    }
}

struct TogglePill: View {
    let title: String
    let icon: String
    @Binding var isOn: Bool

    var body: some View {
        Button {
            withAnimation(.easeOut(duration: 0.14)) {
                isOn.toggle()
            }
        } label: {
            HStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.system(size: 10.5))
                Text(title)
                    .font(.system(size: 11, weight: isOn ? .semibold : .medium))
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 4.5)
            .background(
                Capsule(style: .continuous)
                    .fill(isOn ? SBTheme.accent.opacity(0.15) : SBTheme.subtleFill)
            )
            .overlay(
                Capsule(style: .continuous)
                    .strokeBorder(isOn ? SBTheme.accent.opacity(0.45) : SBTheme.hairline, lineWidth: 0.75)
            )
            .foregroundStyle(isOn ? SBTheme.accent : Color.secondary)
        }
        .buttonStyle(.plain)
    }
}

// MARK: - Editorial Transcript Cards

struct MessageCardView: View {
    let msg: ChatMessageDTO
    let onCopy: () -> Void

    @StateObject private var hover = HoverTracker()
    @StateObject private var copyMsg = CopyFeedbackTracker()

    private var isUser: Bool { msg.role == "user" }
    private var isSystem: Bool { msg.role == "system" || msg.role == "developer" }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                HStack(spacing: 6) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 6, style: .continuous)
                            .fill(roleAccent.opacity(0.16))
                            .frame(width: 22, height: 22)
                        Image(systemName: isUser ? "person.fill" : (isSystem ? "gearshape.fill" : "sparkles"))
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(roleAccent)
                    }

                    Text(isUser ? "You" : msg.role.capitalized)
                        .font(.system(size: 12, weight: .bold))
                        .foregroundStyle(.primary)

                    if let model = msg.model, !model.isEmpty, !isUser {
                        Text(model)
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 1.5)
                            .background(Capsule().fill(SBTheme.subtleFill))
                    }
                }

                Spacer()

                if !msg.timestamp.isEmpty {
                    Text(SBFormat.clock(msg.timestamp))
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.tertiary)
                        .help(msg.timestamp)
                }

                Button {
                    copyMsg.trigger(msg.text)
                    onCopy()
                } label: {
                    Image(systemName: copyMsg.copied ? "checkmark" : "doc.on.doc")
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(copyMsg.copied ? Color.green : Color.secondary)
                        .frame(width: 24, height: 24)
                        .background(RoundedRectangle(cornerRadius: 6).fill(SBTheme.subtleFill))
                }
                .buttonStyle(.plain)
                .opacity(hover.isHovered || copyMsg.copied ? 1 : 0.25)
                .help("Copy message")
            }

            if let reasoning = msg.reasoning, !reasoning.isEmpty {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(Array(reasoning.enumerated()), id: \.offset) { _, r in
                            Text(r)
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                        }
                    }
                    .padding(.top, 6)
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "brain")
                            .font(.system(size: 10.5))
                        Text("Thought Process · \(reasoning.count)")
                            .font(.system(size: 11, weight: .semibold))
                    }
                    .foregroundStyle(.purple)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .fill(Color.purple.opacity(0.08))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .strokeBorder(Color.purple.opacity(0.18), lineWidth: 0.75)
                )
            }

            if let tools = msg.tools, !tools.isEmpty {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(tools) { t in
                            VStack(alignment: .leading, spacing: 3) {
                                Text("\(t.kind.uppercased()) · \(t.name)")
                                    .font(.system(size: 10.5, weight: .bold, design: .monospaced))
                                    .foregroundStyle(.teal)
                                if !t.content.isEmpty {
                                    Text(String(t.content.prefix(1400)))
                                        .font(.system(size: 10.5, design: .monospaced))
                                        .foregroundStyle(.secondary)
                                        .textSelection(.enabled)
                                }
                            }
                            .padding(8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                RoundedRectangle(cornerRadius: 7, style: .continuous)
                                    .fill(SBTheme.codeSurface)
                            )
                        }
                    }
                    .padding(.top, 6)
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "wrench.and.screwdriver")
                            .font(.system(size: 10.5))
                        Text("Tool Activity · \(tools.count)")
                            .font(.system(size: 11, weight: .semibold))
                    }
                    .foregroundStyle(.teal)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .fill(Color.teal.opacity(0.08))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 9, style: .continuous)
                        .strokeBorder(Color.teal.opacity(0.18), lineWidth: 0.75)
                )
            }

            if !msg.text.isEmpty {
                MarkdownContentView(markdown: msg.text)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        .background(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .fill(
                    isUser
                        ? SBTheme.accent.opacity(0.08)
                        : (isSystem ? Color.orange.opacity(0.07) : SBTheme.cardSurface)
                )
        )
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(
                    isUser ? SBTheme.accent.opacity(0.26) : (isSystem ? Color.orange.opacity(0.25) : SBTheme.hairline),
                    lineWidth: 0.75
                )
        )
        .onHover { hover.isHovered = $0 }
    }

    private var roleAccent: Color {
        if isUser { return SBTheme.accent }
        if isSystem { return .orange }
        return Color(red: 0.16, green: 0.78, blue: 0.54)
    }
}

// MARK: - Markdown Rendering

private enum MarkdownSegment {
    case prose(String)
    case code(language: String, content: String)
}

private func parseMarkdownSegments(_ input: String) -> [MarkdownSegment] {
    var segments: [MarkdownSegment] = []
    var proseLines: [String] = []
    var codeLines: [String] = []
    var inCode = false
    var codeLang = ""

    for rawLine in input.components(separatedBy: .newlines) {
        let trimmed = rawLine.trimmingCharacters(in: .whitespaces)
        if trimmed.hasPrefix("```") {
            if inCode {
                segments.append(.code(language: codeLang, content: codeLines.joined(separator: "\n")))
                codeLines.removeAll()
                codeLang = ""
                inCode = false
            } else {
                let prose = proseLines.joined(separator: "\n").trimmingCharacters(in: .newlines)
                if !prose.isEmpty {
                    segments.append(.prose(prose))
                }
                proseLines.removeAll()
                codeLang = String(trimmed.dropFirst(3)).trimmingCharacters(in: .whitespaces)
                inCode = true
            }
        } else if inCode {
            codeLines.append(rawLine)
        } else {
            proseLines.append(rawLine)
        }
    }

    if inCode {
        segments.append(.code(language: codeLang, content: codeLines.joined(separator: "\n")))
    } else {
        let prose = proseLines.joined(separator: "\n").trimmingCharacters(in: .newlines)
        if !prose.isEmpty {
            segments.append(.prose(prose))
        }
    }
    return segments
}

private func inlineMarkdownText(_ source: String, font: Font = .system(size: 13)) -> Text {
    let options = AttributedString.MarkdownParsingOptions(
        interpretedSyntax: .inlineOnlyPreservingWhitespace
    )
    if let attributed = try? AttributedString(markdown: source, options: options) {
        return Text(attributed).font(font)
    }
    return Text(source).font(font)
}

struct MarkdownContentView: View {
    let markdown: String

    var body: some View {
        let segments = parseMarkdownSegments(markdown)
        VStack(alignment: .leading, spacing: 10) {
            ForEach(Array(segments.enumerated()), id: \.offset) { _, segment in
                switch segment {
                case .code(let language, let content):
                    CodeBlockCard(language: language, code: content)
                case .prose(let text):
                    ProseBlockView(text: text)
                }
            }
        }
    }
}

struct ProseBlockView: View {
    let text: String

    var body: some View {
        let lines = text.components(separatedBy: .newlines)
        VStack(alignment: .leading, spacing: 5) {
            ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                let trimmed = line.trimmingCharacters(in: .whitespaces)
                if trimmed.isEmpty {
                    Spacer().frame(height: 4)
                } else if trimmed == "---" || trimmed == "***" {
                    Rectangle().fill(SBTheme.hairline).frame(height: 1).padding(.vertical, 4)
                } else if trimmed.hasPrefix("### ") {
                    inlineMarkdownText(String(trimmed.dropFirst(4)), font: .system(size: 13.5, weight: .bold))
                        .padding(.top, 4)
                        .textSelection(.enabled)
                } else if trimmed.hasPrefix("## ") {
                    inlineMarkdownText(String(trimmed.dropFirst(3)), font: .system(size: 15, weight: .bold))
                        .padding(.top, 6)
                        .textSelection(.enabled)
                } else if trimmed.hasPrefix("# ") {
                    inlineMarkdownText(String(trimmed.dropFirst(2)), font: .system(size: 16.5, weight: .bold))
                        .padding(.top, 6)
                        .textSelection(.enabled)
                } else if trimmed.hasPrefix("> ") {
                    HStack(alignment: .top, spacing: 10) {
                        RoundedRectangle(cornerRadius: 1.5)
                            .fill(SBTheme.accent.opacity(0.65))
                            .frame(width: 3)
                        inlineMarkdownText(String(trimmed.dropFirst(2)))
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                    .padding(.vertical, 3)
                } else if trimmed.hasPrefix("- ") || trimmed.hasPrefix("* ") {
                    HStack(alignment: .top, spacing: 7) {
                        Circle()
                            .fill(SBTheme.accent.opacity(0.75))
                            .frame(width: 4.5, height: 4.5)
                            .padding(.top, 6)
                        inlineMarkdownText(String(trimmed.dropFirst(2)))
                            .textSelection(.enabled)
                    }
                    .padding(.leading, 4)
                } else {
                    inlineMarkdownText(line)
                        .lineSpacing(2.5)
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
    }
}

struct CodeBlockCard: View {
    let language: String
    let code: String

    @StateObject private var copyState = CopyFeedbackTracker()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(language.isEmpty ? "plaintext" : language)
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(RoundedRectangle(cornerRadius: 4).fill(SBTheme.subtleFill))
                Spacer()
                Button {
                    copyState.trigger(code)
                } label: {
                    Label(copyState.copied ? "Copied" : "Copy", systemImage: copyState.copied ? "checkmark" : "doc.on.doc")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(copyState.copied ? Color.green : Color.secondary)
                }
                .buttonStyle(.plain)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(SBTheme.subtleFill)

            ScrollView(.horizontal, showsIndicators: false) {
                Text(code)
                    .font(.system(size: 11.5, design: .monospaced))
                    .lineSpacing(2)
                    .textSelection(.enabled)
                    .padding(12)
            }
        }
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(SBTheme.codeSurface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(SBTheme.hairline, lineWidth: 0.75)
        )
    }
}
