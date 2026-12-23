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

    var targetSessionsCount: Int {
        targetSessionIDsForAction.count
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

    var body: some View {
        NavigationSplitView {
            SidebarView(vm: vm)
                .navigationSplitViewColumnWidth(min: 210, ideal: 235, max: 280)
        } content: {
            SessionFeedView(vm: vm)
                .navigationSplitViewColumnWidth(min: 290, ideal: 340, max: 430)
        } detail: {
            DetailPaneView(vm: vm)
                .frame(minWidth: 460)
        }
        .navigationSplitViewStyle(.balanced)
        .toolbar {
            ToolbarItemGroup(placement: .primaryAction) {
                Button {
                    Task { await vm.refreshAll() }
                } label: {
                    Label("Refresh", systemImage: "arrow.clockwise")
                }
                .help("Refresh harnesses and sessions")

                Button {
                    vm.showExportSheet = true
                } label: {
                    Label(
                        vm.targetSessionsCount > 1 ? "Export (\(vm.targetSessionsCount))" : "Export",
                        systemImage: "square.and.arrow.up"
                    )
                }
                .disabled(vm.targetSessionsCount == 0)

                Button {
                    vm.showMigrateSheet = true
                } label: {
                    Label(
                        vm.targetSessionsCount > 1 ? "Migrate (\(vm.targetSessionsCount))" : "Migrate",
                        systemImage: "arrow.left.arrow.right"
                    )
                }
                .buttonStyle(.borderedProminent)
                .disabled(vm.targetSessionsCount == 0)
            }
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

struct SidebarView: View {
    @ObservedObject var vm: BridgeViewModel

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                // Brand header card
                HStack(spacing: 10) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(
                                LinearGradient(
                                    colors: [Color.indigo, Color.cyan],
                                    startPoint: .topLeading,
                                    endPoint: .bottomTrailing
                                )
                            )
                            .frame(width: 34, height: 34)
                        Image(systemName: "point.3.connected.trianglepath.dotted")
                            .font(.system(size: 16, weight: .semibold))
                            .foregroundStyle(.white)
                    }
                    VStack(alignment: .leading, spacing: 1) {
                        Text("Sessions Bridge")
                            .font(.system(size: 13.5, weight: .semibold))
                        Text("\(vm.harnesses.filter(\.installed).count) harnesses active")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                }
                .padding(10)
                .background(
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .fill(Color.primary.opacity(0.045))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.75)
                )

                VStack(alignment: .leading, spacing: 4) {
                    Text("HARNESSES")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 8)
                        .padding(.bottom, 2)

                    SidebarPillRow(
                        title: "All Installed",
                        icon: "square.grid.2x2",
                        color: .indigo,
                        count: vm.totalSessionCount,
                        isSelected: vm.selection == .allHarnesses
                    ) {
                        vm.selection = .allHarnesses
                        vm.checkedSessionIDs.removeAll()
                        Task { await vm.loadSessions() }
                    }

                    ForEach(vm.harnesses) { h in
                        SidebarPillRow(
                            title: h.shortName,
                            icon: h.iconName,
                            color: HarnessInfo.accentColor(for: h.name),
                            count: h.session_count,
                            dimmed: !h.installed,
                            isSelected: vm.selection == .harness(h.name)
                        ) {
                            vm.selection = .harness(h.name)
                            vm.checkedSessionIDs.removeAll()
                            Task { await vm.loadSessions() }
                        }
                    }
                }

                VStack(alignment: .leading, spacing: 6) {
                    Text("EXTERNAL EXPORTS")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 8)

                    if case .exportedFolder(let url) = vm.selection {
                        SidebarPillRow(
                            title: url.lastPathComponent,
                            icon: "folder.fill",
                            color: .orange,
                            count: vm.sessions.count,
                            isSelected: true
                        ) {}
                    }

                    Button {
                        vm.pickExportedFolder()
                    } label: {
                        HStack(spacing: 8) {
                            Image(systemName: "folder.badge.plus")
                                .foregroundStyle(.secondary)
                            Text("Open Exported Folder…")
                                .font(.system(size: 12.5, weight: .medium))
                            Spacer()
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 7)
                        .background(
                            RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .fill(Color.primary.opacity(0.04))
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.75)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(12)
        }
        .background(.ultraThinMaterial)
    }
}

final class HoverTracker: ObservableObject {
    @Published var isHovered = false
}

struct SidebarPillRow: View {
    let title: String
    let icon: String
    let color: Color
    let count: Int?
    var dimmed: Bool = false
    let isSelected: Bool
    let action: () -> Void

    @StateObject private var hover = HoverTracker()

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Circle()
                    .fill(color.opacity(dimmed ? 0.35 : 0.9))
                    .frame(width: 8, height: 8)
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(isSelected ? .white : (dimmed ? .secondary : .primary))
                    .frame(width: 16)
                Text(title)
                    .font(.system(size: 12.5, weight: isSelected ? .semibold : .medium))
                    .foregroundStyle(isSelected ? .white : (dimmed ? .secondary : .primary))
                    .lineLimit(1)
                Spacer()
                if let count {
                    Text("\(count)")
                        .font(.system(size: 11, weight: .medium).monospacedDigit())
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(
                            Capsule(style: .continuous)
                                .fill(isSelected ? Color.white.opacity(0.22) : Color.primary.opacity(0.07))
                        )
                        .foregroundStyle(isSelected ? .white : .secondary)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(
                        isSelected
                            ? AnyShapeStyle(LinearGradient(colors: [Color.indigo, Color.indigo.opacity(0.85)], startPoint: .leading, endPoint: .trailing))
                            : AnyShapeStyle(hover.isHovered ? Color.primary.opacity(0.055) : Color.clear)
                    )
            )
            .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { hover.isHovered = $0 }
    }
}

struct SessionFeedView: View {
    @ObservedObject var vm: BridgeViewModel

    var body: some View {
        VStack(spacing: 0) {
            // Search & Controls Header
            VStack(spacing: 8) {
                HStack(spacing: 8) {
                    Image(systemName: "magnifyingglass")
                        .foregroundStyle(.secondary)
                        .font(.system(size: 12.5))
                    TextField("Search title, ID, workspace…", text: $vm.searchText)
                        .textFieldStyle(.plain)
                        .font(.system(size: 12.5))
                    if !vm.searchText.isEmpty {
                        Button {
                            vm.searchText = ""
                        } label: {
                            Image(systemName: "xmark.circle.fill")
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(Color.primary.opacity(0.05))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.75)
                )

                HStack {
                    if vm.checkedSessionIDs.isEmpty {
                        Text("\(vm.filteredSessions.count) sessions")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                        if !vm.filteredSessions.isEmpty {
                            Button("Select All") { vm.selectAllFiltered() }
                                .buttonStyle(.plain)
                                .font(.system(size: 11, weight: .medium))
                                .foregroundStyle(.indigo)
                        }
                    } else {
                        Text("\(vm.checkedSessionIDs.count) selected")
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(.indigo)
                        Button("Clear") { vm.clearSelection() }
                            .buttonStyle(.plain)
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Picker("Limit", selection: $vm.limit) {
                        Text("50").tag(50)
                        Text("100").tag(100)
                        Text("250").tag(250)
                        Text("All").tag(0)
                    }
                    .pickerStyle(.menu)
                    .controlSize(.small)
                    .onChange(of: vm.limit) { _, _ in
                        Task { await vm.loadSessions() }
                    }
                }
                .padding(.horizontal, 2)
            }
            .padding(12)

            Divider().opacity(0.5)

            if vm.isLoadingSessions {
                VStack(spacing: 10) {
                    Spacer()
                    ProgressView()
                    Text("Loading sessions…")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                    Spacer()
                }
            } else if vm.filteredSessions.isEmpty {
                VStack(spacing: 10) {
                    Spacer()
                    Image(systemName: "tray")
                        .font(.system(size: 28))
                        .foregroundStyle(.secondary)
                    Text("No sessions found")
                        .font(.system(size: 13, weight: .semibold))
                    Text("Try switching harness or clearing the search filter.")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                    Spacer()
                }
                .padding()
            } else {
                ScrollView {
                    LazyVStack(spacing: 8) {
                        ForEach(vm.filteredSessions) { item in
                            SessionCardRow(
                                item: item,
                                isActive: vm.activeSession?.id == item.id,
                                isChecked: vm.checkedSessionIDs.contains(item.id),
                                onSelect: {
                                    vm.activeSession = item
                                    Task { await vm.loadDetail(for: item) }
                                },
                                onToggleCheck: {
                                    vm.toggleCheck(item)
                                }
                            )
                        }
                    }
                    .padding(10)
                }
            }
        }
        .background(Color(NSColor.windowBackgroundColor))
    }
}

struct SessionCardRow: View {
    let item: SessionSummary
    let isActive: Bool
    let isChecked: Bool
    let onSelect: () -> Void
    let onToggleCheck: () -> Void

    @StateObject private var hover = HoverTracker()

    var body: some View {
        let color = HarnessInfo.accentColor(for: item.harness)
        HStack(alignment: .top, spacing: 8) {
            Button(action: onToggleCheck) {
                Image(systemName: isChecked ? "checkmark.circle.fill" : "circle")
                    .font(.system(size: 15))
                    .foregroundStyle(isChecked ? Color.indigo : Color.secondary.opacity(0.55))
                    .padding(.top, 2)
            }
            .buttonStyle(.plain)

            VStack(alignment: .leading, spacing: 5) {
                HStack(spacing: 6) {
                    Text(item.harness.uppercased())
                        .font(.system(size: 9.5, weight: .bold))
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Capsule(style: .continuous).fill(color.opacity(0.16)))
                        .foregroundStyle(color)

                    Spacer()

                    Text(item.shortDate)
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                }

                Text(item.title)
                    .font(.system(size: 12.5, weight: .semibold))
                    .lineLimit(2)
                    .multilineTextAlignment(.leading)

                HStack(spacing: 8) {
                    Label(item.workspaceName, systemImage: "folder")
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    Spacer()
                    Text("\(item.messages) msgs")
                        .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(10)
        .background(
            RoundedRectangle(cornerRadius: 13, style: .continuous)
                .fill(
                    isActive
                        ? Color.indigo.opacity(0.11)
                        : (hover.isHovered ? Color.primary.opacity(0.045) : Color.primary.opacity(0.025))
                )
        )
        .overlay(
            RoundedRectangle(cornerRadius: 13, style: .continuous)
                .strokeBorder(
                    isActive ? Color.indigo.opacity(0.55) : Color.primary.opacity(0.08),
                    lineWidth: isActive ? 1.25 : 0.75
                )
        )
        .contentShape(RoundedRectangle(cornerRadius: 13, style: .continuous))
        .onTapGesture(perform: onSelect)
        .onHover { hover.isHovered = $0 }
    }
}

struct DetailPaneView: View {
    @ObservedObject var vm: BridgeViewModel

    var body: some View {
        if let active = vm.activeSession {
            VStack(spacing: 0) {
                // Header card
                VStack(alignment: .leading, spacing: 10) {
                    HStack(alignment: .top) {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(active.title)
                                .font(.system(size: 16, weight: .bold))
                                .textSelection(.enabled)

                            HStack(spacing: 6) {
                                let color = HarnessInfo.accentColor(for: active.harness)
                                Text(active.harness.capitalized)
                                    .font(.system(size: 11, weight: .semibold))
                                    .padding(.horizontal, 9)
                                    .padding(.vertical, 3)
                                    .background(Capsule(style: .continuous).fill(color.opacity(0.16)))
                                    .foregroundStyle(color)

                                if let model = active.model, !model.isEmpty {
                                    MetadataChip(icon: "cpu", text: model)
                                }

                                if !active.cwd.isEmpty {
                                    Button {
                                        NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: active.cwd)
                                    } label: {
                                        MetadataChip(icon: "folder", text: active.cwd)
                                    }
                                    .buttonStyle(.plain)
                                    .help("Reveal workspace in Finder")
                                }
                            }
                        }
                        Spacer()

                        if let detail = vm.sessionDetail {
                            Button {
                                NSPasteboard.general.clearContents()
                                NSPasteboard.general.setString(detail.toMarkdown(), forType: .string)
                                vm.statusBanner = "Copied Markdown transcript to clipboard"
                            } label: {
                                Label("Copy MD", systemImage: "doc.on.doc")
                                    .font(.system(size: 11.5, weight: .medium))
                                    .padding(.horizontal, 10)
                                    .padding(.vertical, 6)
                                    .background(
                                        RoundedRectangle(cornerRadius: 9, style: .continuous)
                                            .fill(Color.primary.opacity(0.06))
                                    )
                            }
                            .buttonStyle(.plain)
                        }
                    }

                    // Toggle pills
                    HStack(spacing: 8) {
                        TogglePill(title: "Tools", icon: "wrench.and.screwdriver", isOn: $vm.includeTools)
                        TogglePill(title: "Reasoning", icon: "brain", isOn: $vm.includeReasoning)
                        TogglePill(title: "System", icon: "gearshape", isOn: $vm.includeDeveloper)
                        Spacer()
                        Text("ID: \(active.session_id)")
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                            .lineLimit(1)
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
                .padding(14)
                .background(
                    RoundedRectangle(cornerRadius: 16, style: .continuous)
                        .fill(Color.primary.opacity(0.035))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 16, style: .continuous)
                        .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.75)
                )
                .padding([.top, .horizontal], 14)

                if let banner = vm.statusBanner {
                    HStack(spacing: 6) {
                        Image(systemName: "checkmark.circle.fill")
                            .foregroundStyle(.green)
                        Text(banner)
                            .font(.system(size: 11.5))
                        Spacer()
                        Button {
                            vm.statusBanner = nil
                        } label: {
                            Image(systemName: "xmark")
                                .font(.system(size: 10))
                        }
                        .buttonStyle(.plain)
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 7)
                    .background(
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(Color.green.opacity(0.12))
                    )
                    .padding(.horizontal, 14)
                    .padding(.top, 8)
                }

                // Transcript Stream
                if vm.isLoadingDetail {
                    VStack(spacing: 10) {
                        Spacer()
                        ProgressView()
                        Text("Loading transcript…")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                        Spacer()
                    }
                } else if let detail = vm.sessionDetail {
                    ScrollView {
                        LazyVStack(spacing: 12) {
                            ForEach(Array(detail.messages.enumerated()), id: \.offset) { _, msg in
                                MessageCardView(msg: msg)
                            }
                        }
                        .padding(14)
                    }
                }
            }
            .background(Color(NSColor.textBackgroundColor).opacity(0.45))
        } else {
            VStack(spacing: 12) {
                Spacer()
                ZStack {
                    RoundedRectangle(cornerRadius: 20, style: .continuous)
                        .fill(Color.indigo.opacity(0.10))
                        .frame(width: 64, height: 64)
                    Image(systemName: "bubble.left.and.text.bubble.right")
                        .font(.system(size: 28))
                        .foregroundStyle(.indigo)
                }
                Text("Select a session to inspect")
                    .font(.system(size: 15, weight: .semibold))
                Text("Preview transcripts, export Markdown/JSON, or migrate sessions across Codex, Claude Code, Antigravity, T3 Code, Cursor / Grok Build, and OpenCode.")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 340)
                Spacer()
            }
            .padding()
        }
    }
}

struct MetadataChip: View {
    let icon: String
    let text: String

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: icon)
                .font(.system(size: 10))
            Text(text)
                .font(.system(size: 11))
                .lineLimit(1)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 3)
        .background(
            Capsule(style: .continuous)
                .fill(Color.primary.opacity(0.055))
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
            isOn.toggle()
        } label: {
            HStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.system(size: 10.5))
                Text(title)
                    .font(.system(size: 11, weight: .medium))
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(
                Capsule(style: .continuous)
                    .fill(isOn ? Color.indigo.opacity(0.16) : Color.primary.opacity(0.04))
            )
            .overlay(
                Capsule(style: .continuous)
                    .strokeBorder(isOn ? Color.indigo.opacity(0.45) : Color.primary.opacity(0.09), lineWidth: 0.75)
            )
            .foregroundStyle(isOn ? Color.indigo : Color.secondary)
        }
        .buttonStyle(.plain)
    }
}

struct MessageCardView: View {
    let msg: ChatMessageDTO

    private var isUser: Bool { msg.role == "user" }
    private var isSystem: Bool { msg.role == "system" || msg.role == "developer" }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                HStack(spacing: 6) {
                    Image(systemName: isUser ? "person.fill" : (isSystem ? "gearshape.fill" : "sparkles"))
                        .font(.system(size: 10.5))
                    Text(msg.role.capitalized)
                        .font(.system(size: 11.5, weight: .semibold))
                    if let model = msg.model, !model.isEmpty, !isUser {
                        Text("· \(model)")
                            .font(.system(size: 10.5))
                            .foregroundStyle(.secondary)
                    }
                }
                .foregroundStyle(isUser ? Color.indigo : (isSystem ? Color.orange : Color.primary))

                Spacer()

                if !msg.timestamp.isEmpty {
                    Text(msg.timestamp)
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                }

                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(msg.text, forType: .string)
                } label: {
                    Image(systemName: "doc.on.doc")
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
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
                    .padding(.top, 4)
                } label: {
                    Label("Reasoning (\(reasoning.count))", systemImage: "brain")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(.purple)
                }
                .padding(8)
                .background(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(Color.purple.opacity(0.08))
                )
            }

            if let tools = msg.tools, !tools.isEmpty {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(tools) { t in
                            VStack(alignment: .leading, spacing: 2) {
                                Text("\(t.kind.uppercased()) \(t.name)")
                                    .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                                    .foregroundStyle(.teal)
                                if !t.content.isEmpty {
                                    Text(String(t.content.prefix(1200)))
                                        .font(.system(size: 10.5, design: .monospaced))
                                        .foregroundStyle(.secondary)
                                        .textSelection(.enabled)
                                }
                            }
                            .padding(6)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .fill(Color.primary.opacity(0.04))
                            )
                        }
                    }
                    .padding(.top, 4)
                } label: {
                    Label("Tool activity (\(tools.count))", systemImage: "wrench.and.screwdriver")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(.teal)
                }
                .padding(8)
                .background(
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(Color.teal.opacity(0.08))
                )
            }

            if !msg.text.isEmpty {
                MarkdownContentView(markdown: msg.text)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(12)
        .background(
            RoundedRectangle(cornerRadius: 15, style: .continuous)
                .fill(
                    isUser
                        ? Color.indigo.opacity(0.10)
                        : (isSystem ? Color.orange.opacity(0.08) : Color(NSColor.controlBackgroundColor))
                )
        )
        .overlay(
            RoundedRectangle(cornerRadius: 15, style: .continuous)
                .strokeBorder(
                    isUser ? Color.indigo.opacity(0.28) : Color.primary.opacity(0.08),
                    lineWidth: 0.75
                )
        )
    }
}

final class CopyFeedbackTracker: ObservableObject {
    @Published var copied = false

    func trigger(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        copied = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.4) { [weak self] in
            self?.copied = false
        }
    }
}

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

private func inlineMarkdownText(_ source: String, font: Font = .system(size: 12.5)) -> Text {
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
        VStack(alignment: .leading, spacing: 8) {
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
        VStack(alignment: .leading, spacing: 4) {
            ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                let trimmed = line.trimmingCharacters(in: .whitespaces)
                if trimmed.isEmpty {
                    Spacer().frame(height: 3)
                } else if trimmed == "---" || trimmed == "***" {
                    Divider().opacity(0.4).padding(.vertical, 3)
                } else if trimmed.hasPrefix("### ") {
                    inlineMarkdownText(String(trimmed.dropFirst(4)), font: .system(size: 13.5, weight: .semibold))
                        .padding(.top, 3)
                        .textSelection(.enabled)
                } else if trimmed.hasPrefix("## ") {
                    inlineMarkdownText(String(trimmed.dropFirst(3)), font: .system(size: 14.5, weight: .bold))
                        .padding(.top, 4)
                        .textSelection(.enabled)
                } else if trimmed.hasPrefix("# ") {
                    inlineMarkdownText(String(trimmed.dropFirst(2)), font: .system(size: 16, weight: .bold))
                        .padding(.top, 4)
                        .textSelection(.enabled)
                } else if trimmed.hasPrefix("> ") {
                    HStack(alignment: .top, spacing: 8) {
                        RoundedRectangle(cornerRadius: 1.5)
                            .fill(Color.indigo.opacity(0.55))
                            .frame(width: 3)
                        inlineMarkdownText(String(trimmed.dropFirst(2)))
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                    .padding(.vertical, 2)
                } else if trimmed.hasPrefix("- ") || trimmed.hasPrefix("* ") {
                    HStack(alignment: .top, spacing: 6) {
                        Text("•")
                            .font(.system(size: 12.5, weight: .semibold))
                            .foregroundStyle(.secondary)
                        inlineMarkdownText(String(trimmed.dropFirst(2)))
                            .textSelection(.enabled)
                    }
                    .padding(.leading, 4)
                } else {
                    inlineMarkdownText(line)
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
                Text(language.isEmpty ? "code" : language)
                    .font(.system(size: 10, weight: .semibold, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
                Button {
                    copyState.trigger(code)
                } label: {
                    Label(copyState.copied ? "Copied" : "Copy", systemImage: copyState.copied ? "checkmark" : "doc.on.doc")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(copyState.copied ? Color.green : Color.secondary)
                }
                .buttonStyle(.plain)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .background(Color.primary.opacity(0.05))

            Text(code)
                .font(.system(size: 11.5, design: .monospaced))
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(Color(NSColor.textBackgroundColor).opacity(0.75))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.10), lineWidth: 0.75)
        )
    }
}
