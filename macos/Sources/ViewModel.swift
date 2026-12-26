import AppKit
import Foundation
import SwiftUI

struct FeedSection: Identifiable {
    let title: String
    let sessions: [SessionSummary]
    var id: String { title }
}

@MainActor
final class BridgeViewModel: ObservableObject {
    @Published var harnesses: [HarnessInfo] = []
    @Published private(set) var sessions: [SessionSummary] = [] { didSet { rebuildFeed() } }
    @Published private(set) var filteredSessions: [SessionSummary] = []
    @Published private(set) var feedSections: [FeedSection] = []
    @Published private(set) var selection: SidebarSelection = .allHarnesses
    @Published private(set) var activeSession: SessionSummary?
    @Published private(set) var sessionDetail: SessionDetail? { didSet { rebuildTranscript() } }
    @Published private(set) var transcript = Transcript.empty
    @Published var checkedSessionIDs: Set<String> = []

    @Published var searchText: String = "" { didSet { rebuildFeed() } }
    @Published var limit: Int = 100
    // Tools and reasoning are always fetched, then shown or hidden locally so the switch is instant.
    @Published var includeTools: Bool = true { didSet { rebuildTranscript() } }
    @Published var includeReasoning: Bool = true { didSet { rebuildTranscript() } }
    @Published var includeDeveloper: Bool = false

    @Published private(set) var isLoadingHarnesses: Bool = false
    @Published private(set) var isLoadingSessions: Bool = false
    @Published private(set) var isLoadingDetail: Bool = false
    @Published private(set) var listError: String?
    @Published private(set) var detailError: String?
    @Published var errorMessage: String?
    @Published var statusBanner: String?

    @Published var showExportSheet: Bool = false
    @Published var showMigrateSheet: Bool = false
    @Published var showDeleteSheet: Bool = false
    @Published var showUpdateSheet: Bool = false
    @Published var feedWidth: CGFloat = 340
    @Published private(set) var searchFocusRequests = 0
    let updater = AppUpdater.shared

    private struct ListKey: Hashable {
        let selection: SidebarSelection
        let limit: Int
    }

    private var listCache: [ListKey: [SessionSummary]] = [:]
    private var detailCache: [(key: String, detail: SessionDetail)] = []
    private var listRequest = 0
    private var detailRequest = 0
    private var detailTask: Task<Void, Never>?
    private var toastTask: Task<Void, Never>?

    var totalSessionCount: Int {
        harnesses.reduce(0) { $0 + ($1.session_count ?? 0) }
    }

    var isRefreshing: Bool { isLoadingHarnesses || isLoadingSessions }

    /// How many sessions the current source holds in total, when known.
    var sourceTotal: Int? {
        switch selection {
        case .allHarnesses: return harnesses.isEmpty ? nil : totalSessionCount
        case .harness(let name): return harnesses.first { $0.name == name }?.session_count
        case .exportedFolder: return nil
        }
    }

    var targetSessionsForAction: [SessionSummary] {
        if !checkedSessionIDs.isEmpty {
            return sessions.filter { checkedSessionIDs.contains($0.id) }
        }
        return activeSession.map { [$0] } ?? []
    }

    /// Where the engine should look for the sessions being acted on. Naming just their
    /// harnesses avoids a full rescan and never matches a same-id copy in another tool.
    var sourceForAction: SidebarSelection {
        if case .exportedFolder = selection { return selection }
        let names = Set(targetSessionsForAction.map(\.harness)).sorted()
        return names.isEmpty ? selection : .harness(names.joined(separator: ","))
    }

    var targetSessionIDsForAction: [String] { targetSessionsForAction.map(\.session_id) }
    var targetSessionsCount: Int { targetSessionsForAction.count }

    // MARK: Derived content

    private func rebuildFeed() {
        let q = searchText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        filteredSessions = q.isEmpty ? sessions : sessions.filter {
            $0.title.lowercased().contains(q)
                || $0.session_id.lowercased().contains(q)
                || $0.cwd.lowercased().contains(q)
                || $0.harness.lowercased().contains(q)
                || $0.harnessDisplayName.lowercased().contains(q)
                || ($0.model?.lowercased().contains(q) ?? false)
        }
        var order: [String] = []
        var groups: [String: [SessionSummary]] = [:]
        let now = Date()
        for session in filteredSessions {
            let group = SBFormat.dayGroup(session.updated_at, now: now)
            if groups[group] == nil { order.append(group) }
            groups[group, default: []].append(session)
        }
        feedSections = order.map { FeedSection(title: $0, sessions: groups[$0] ?? []) }
    }

    private func rebuildTranscript() {
        guard let detail = sessionDetail else {
            transcript = .empty
            return
        }
        transcript = Transcript(detail: detail, showTools: includeTools, showReasoning: includeReasoning)
    }

    // MARK: Loading

    func refreshAll() async {
        listCache.removeAll()
        detailCache.removeAll()
        async let harnessLoad: Void = loadHarnesses()
        async let sessionLoad: Void = loadSessions()
        _ = await (harnessLoad, sessionLoad)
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

    /// Call after writing to a harness, so counts and lists are read fresh.
    func reloadAfterImport() async {
        listCache.removeAll()
        await loadHarnesses()
    }

    /// Call after deleting sessions, so lists, selection, and counts refresh cleanly.
    func reloadAfterDelete(deletedIDs: Set<String>) async {
        listCache.removeAll()
        detailCache.removeAll { entry in
            deletedIDs.contains { id in entry.key.hasPrefix("\(id)|") }
        }
        checkedSessionIDs.subtract(deletedIDs)
        if let active = activeSession, deletedIDs.contains(active.id) {
            activeSession = nil
            sessionDetail = nil
        }
        async let harnessLoad: Void = loadHarnesses()
        async let sessionLoad: Void = loadSessions()
        _ = await (harnessLoad, sessionLoad)
    }

    func select(_ next: SidebarSelection) {
        guard next != selection || listError != nil else { return }
        selection = next
        checkedSessionIDs.removeAll()
        sessions = listCache[ListKey(selection: next, limit: limit)] ?? []
        if let first = sessions.first { open(first) }
        Task { await loadSessions() }
    }

    func changeLimit(_ next: Int) {
        guard next != limit else { return }
        limit = next
        Task { await loadSessions() }
    }

    func loadSessions() async {
        listRequest += 1
        let request = listRequest
        let key = ListKey(selection: selection, limit: limit)
        isLoadingSessions = true
        listError = nil
        do {
            let loaded = try await BridgeRunner.shared.listSessions(from: key.selection, limit: key.limit > 0 ? key.limit : nil)
            listCache[key] = loaded
            // A newer request owns the screen now.
            guard request == listRequest else { return }
            isLoadingSessions = false
            withAnimation(SBMotion.swap) { sessions = loaded }
            checkedSessionIDs.formIntersection(Set(loaded.map(\.id)))
            if let match = loaded.first(where: { $0.id == activeSession?.id }) {
                open(match)
            } else if let first = loaded.first {
                open(first)
            } else {
                activeSession = nil
                sessionDetail = nil
            }
        } catch {
            guard request == listRequest else { return }
            isLoadingSessions = false
            listError = error.localizedDescription
        }
    }

    /// Show a session. `settle` waits briefly so holding an arrow key doesn't start a load per row.
    func open(_ summary: SessionSummary, settle: Bool = false) {
        let key = detailKey(summary)
        let isShowing = activeSession?.id == summary.id && activeSession?.updated_at == summary.updated_at
        if isShowing && (sessionDetail != nil || isLoadingDetail) { return }
        activeSession = summary
        startDetailLoad(summary, key: key, settle: settle)
    }

    func reloadDetail() {
        guard let active = activeSession else { return }
        startDetailLoad(active, key: detailKey(active), settle: false)
    }

    private func detailKey(_ summary: SessionSummary) -> String {
        "\(summary.id)|\(summary.updated_at)|\(includeDeveloper)"
    }

    private func startDetailLoad(_ summary: SessionSummary, key: String, settle: Bool) {
        detailTask?.cancel()
        detailRequest += 1
        let request = detailRequest
        detailError = nil
        if let hit = detailCache.first(where: { $0.key == key }) {
            isLoadingDetail = false
            sessionDetail = hit.detail
            return
        }
        isLoadingDetail = true
        sessionDetail = nil
        var folder: URL?
        if case .exportedFolder(let url) = selection { folder = url }
        let developer = includeDeveloper
        detailTask = Task {
            if settle {
                try? await Task.sleep(nanoseconds: 160_000_000)
                guard !Task.isCancelled else { return }
            }
            do {
                let detail = try await BridgeRunner.shared.loadSessionDetail(
                    summary: summary,
                    exportedFolder: folder,
                    includeTools: true,
                    includeReasoning: true,
                    includeDeveloper: developer
                )
                guard request == detailRequest else { return }
                isLoadingDetail = false
                if let detail {
                    detailCache.append((key, detail))
                    if detailCache.count > 6 { detailCache.removeFirst() }
                    sessionDetail = detail
                } else {
                    detailError = "This session is no longer in \(summary.harnessDisplayName)'s storage."
                }
            } catch {
                guard request == detailRequest else { return }
                isLoadingDetail = false
                detailError = error.localizedDescription
            }
        }
    }

    // MARK: Navigation and selection

    func step(by offset: Int) {
        guard !filteredSessions.isEmpty else { return }
        let current = filteredSessions.firstIndex { $0.id == activeSession?.id }
        let next = current.map { min(max($0 + offset, 0), filteredSessions.count - 1) } ?? 0
        withAnimation(SBMotion.move) { open(filteredSessions[next], settle: true) }
    }

    func toggleCheck(_ summary: SessionSummary) {
        if checkedSessionIDs.remove(summary.id) == nil {
            checkedSessionIDs.insert(summary.id)
        }
    }

    func checkRange(to summary: SessionSummary) {
        guard let end = filteredSessions.firstIndex(where: { $0.id == summary.id }) else { return }
        let start = filteredSessions.firstIndex { $0.id == activeSession?.id } ?? end
        for s in filteredSessions[min(start, end)...max(start, end)] { checkedSessionIDs.insert(s.id) }
    }

    func selectAllFiltered() {
        checkedSessionIDs.formUnion(filteredSessions.map(\.id))
    }

    func clearSelection() { checkedSessionIDs.removeAll() }
    func requestSearchFocus() { searchFocusRequests += 1 }

    /// Act on one row, unless it is already part of the checked set.
    func focusAction(on summary: SessionSummary) {
        if !checkedSessionIDs.contains(summary.id) { checkedSessionIDs.removeAll() }
        open(summary)
    }

    // MARK: Actions

    func copyTranscript() {
        guard let detail = sessionDetail else { return }
        copy(detail.toMarkdown(), message: "Transcript copied as Markdown")
    }

    func copy(_ text: String, message: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        showToast(message)
    }

    func showToast(_ message: String) {
        toastTask?.cancel()
        withAnimation(SBMotion.move) { statusBanner = message }
        toastTask = Task {
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            guard !Task.isCancelled else { return }
            withAnimation(SBMotion.swap) { statusBanner = nil }
        }
    }

    func pickExportedFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.message = "Choose a folder of exported sessions, or one .md, .txt or .json transcript"
        if panel.runModal() == .OK, let url = panel.url {
            select(.exportedFolder(url))
        }
    }
}
