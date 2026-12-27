import AppKit
import SwiftUI

struct SessionFeedView: View {
    @ObservedObject var vm: BridgeViewModel

    @FocusState private var searchFocused: Bool
    @FocusState private var listFocused: Bool
    @Namespace private var namespace
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var title: String {
        switch vm.selection {
        case .allHarnesses: return "All sessions"
        case .harness(let h): return HarnessInfo.displayName(for: h)
        case .exportedFolder(let url): return url.lastPathComponent
        }
    }

    private var countLine: String {
        if vm.isLoadingSessions && vm.sessions.isEmpty { return "" }
        if !vm.searchText.isEmpty { return "\(vm.filteredSessions.count) of \(vm.sessions.count) match" }
        if let total = vm.sourceTotal, total > vm.sessions.count { return "\(vm.sessions.count) of \(total)" }
        return "\(vm.sessions.count) total"
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            content
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            if !vm.checkedSessionIDs.isEmpty {
                SelectionTray(vm: vm)
                    .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .clipped()
        .background(SBTheme.feed)
        .onChange(of: vm.searchFocusRequests) { _, _ in searchFocused = true }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(title)
                    .font(SBFont.heading)
                    .foregroundStyle(SBTheme.ink)
                    .lineLimit(1)
                Spacer(minLength: 4)
                Text(countLine)
                    .font(SBFont.small.monospacedDigit())
                    .foregroundStyle(SBTheme.inkTertiary)
                    .contentTransition(.numericText())
                    .lineLimit(1)
                Picker("Sessions to load", selection: Binding(get: { vm.limit }, set: { vm.changeLimit($0) })) {
                    Text("Newest 50").tag(50)
                    Text("Newest 100").tag(100)
                    Text("Newest 250").tag(250)
                    Text("Everything").tag(0)
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .controlSize(.small)
                .fixedSize()
            }
            .frame(height: 24)

            HStack(spacing: 7) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(SBTheme.inkTertiary)
                TextField("Search title, folder, model or ID", text: $vm.searchText)
                    .textFieldStyle(.plain)
                    .font(SBFont.label)
                    .focused($searchFocused)
                    .onKeyPress(.downArrow) { vm.step(by: 1); return .handled }
                    .onKeyPress(.upArrow) { vm.step(by: -1); return .handled }
                    .onKeyPress(.escape) {
                        vm.searchText = ""
                        listFocused = true
                        return .handled
                    }
                if !vm.searchText.isEmpty {
                    Button { vm.searchText = "" } label: {
                        Image(systemName: "xmark.circle.fill").foregroundStyle(SBTheme.inkTertiary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Clear search")
                }
            }
            .padding(.horizontal, 10)
            .frame(height: 32)
            .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.wash))
            .overlay {
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(SBTheme.accent, lineWidth: 1.5)
                    .opacity(searchFocused ? 1 : 0)
            }
            .animation(SBMotion.quick, value: searchFocused)
        }
        .padding(.horizontal, 14)
        .padding(.top, 12)
        .padding(.bottom, 8)
    }

    @ViewBuilder
    private var content: some View {
        if let error = vm.listError, vm.sessions.isEmpty {
            FailureView(title: "Couldn't read sessions", message: error) { Task { await vm.loadSessions() } }
        } else if vm.sessions.isEmpty && vm.isLoadingSessions {
            FeedSkeleton().transition(.arrive)
        } else if vm.filteredSessions.isEmpty {
            VStack(alignment: .leading, spacing: 10) {
                Text(vm.searchText.isEmpty ? "No sessions here yet" : "Nothing matches “\(vm.searchText)”")
                    .font(SBFont.heading)
                    .foregroundStyle(SBTheme.ink)
                Text(vm.searchText.isEmpty
                    ? "Sessions show up here once this tool has saved one."
                    : "Search covers the sessions loaded above. Load more, or clear the search.")
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.inkSecondary)
                if !vm.searchText.isEmpty {
                    Button("Clear search") { vm.searchText = "" }.buttonStyle(SBButtonStyle())
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .padding(.horizontal, 24)
            .padding(.top, 28)
        } else {
            list.transition(.arrive)
        }
    }

    private var list: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 1, pinnedViews: .sectionHeaders) {
                    ForEach(vm.feedSections) { section in
                        Section {
                            ForEach(section.sessions) { item in row(item) }
                        } header: {
                            Text(section.title)
                                .font(.system(size: 11.5, weight: .semibold))
                                .foregroundStyle(SBTheme.inkSecondary)
                                .padding(.horizontal, 10)
                                .padding(.top, 12)
                                .padding(.bottom, 5)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(SBTheme.feed)
                        }
                    }
                }
                .padding(.horizontal, 8)
                .padding(.bottom, 12)
            }
            .focusable()
            .focusEffectDisabled()
            .focused($listFocused)
            .onAppear { if !searchFocused { listFocused = true } }
            .onKeyPress(.downArrow) { vm.step(by: 1); return .handled }
            .onKeyPress(.upArrow) { vm.step(by: -1); return .handled }
            .onKeyPress(.space) {
                guard let active = vm.activeSession else { return .ignored }
                withAnimation(SBMotion.move) { vm.toggleCheck(active) }
                return .handled
            }
            .onKeyPress(.escape) {
                guard !vm.checkedSessionIDs.isEmpty else { return .ignored }
                withAnimation(SBMotion.move) { vm.clearSelection() }
                return .handled
            }
            .onChange(of: vm.activeSession?.id) { _, id in
                // No anchor: scrolls only when the row is out of view.
                if let id { withAnimation(reduceMotion ? nil : SBMotion.quick) { proxy.scrollTo(id) } }
            }
        }
    }

    private func row(_ item: SessionSummary) -> some View {
        SessionRow(
            item: item,
            showsHarness: vm.selection == .allHarnesses,
            isActive: vm.activeSession?.id == item.id,
            isChecked: vm.checkedSessionIDs.contains(item.id),
            anyChecked: !vm.checkedSessionIDs.isEmpty,
            namespace: namespace,
            onSelect: {
                let flags = NSEvent.modifierFlags
                listFocused = true
                withAnimation(SBMotion.move) {
                    if flags.contains(.command) {
                        vm.toggleCheck(item)
                    } else if flags.contains(.shift) {
                        vm.checkRange(to: item)
                    } else {
                        vm.open(item)
                    }
                }
            },
            onToggleCheck: { withAnimation(SBMotion.move) { vm.toggleCheck(item) } }
        )
        .id(item.id)
        .contextMenu {
            Button("Migrate…") { vm.focusAction(on: item); vm.showMigrateSheet = true }
            Button("Export…") { vm.focusAction(on: item); vm.showExportSheet = true }
            Divider()
            Button("Copy session ID") { vm.copy(item.session_id, message: "Session ID copied") }
            if !item.cwd.isEmpty {
                Button("Show folder in Finder") {
                    NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: item.cwd)
                }
            }
        }
    }
}

private struct SessionRow: View {
    let item: SessionSummary
    let showsHarness: Bool
    let isActive: Bool
    let isChecked: Bool
    let anyChecked: Bool
    let namespace: Namespace.ID
    let onSelect: () -> Void
    let onToggleCheck: () -> Void

    @Local private var hovering = false

    var body: some View {
        let showCheck = isChecked || hovering || anyChecked
        HStack(alignment: .top, spacing: 10) {
            // The badge turns over into a checkbox, so the title never shifts.
            Button(action: onToggleCheck) {
                ZStack {
                    HarnessGlyph(harness: item.harness, size: 24)
                        .opacity(showCheck ? 0 : 1)
                        .scaleEffect(showCheck ? 0.7 : 1)
                    Image(systemName: isChecked ? "checkmark.circle.fill" : "circle")
                        .font(.system(size: 17))
                        .contentTransition(.symbolEffect(.replace))
                        .foregroundStyle(isChecked ? SBTheme.accentText : SBTheme.inkTertiary)
                        .opacity(showCheck ? 1 : 0)
                        .scaleEffect(showCheck ? 1 : 0.7)
                }
                .frame(width: 24, height: 24)
                .contentShape(Rectangle())
                .animation(SBMotion.quick, value: showCheck)
            }
            .buttonStyle(.plain)
            .accessibilityLabel(isChecked ? "Deselect" : "Select")

            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(item.title.isEmpty ? "Untitled session" : item.title)
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(SBTheme.ink)
                        .lineLimit(1)
                    Spacer(minLength: 0)
                    Text(SBFormat.rowTime(item.updated_at))
                        .font(SBFont.small.monospacedDigit())
                        .foregroundStyle(SBTheme.inkTertiary)
                        .fixedSize()
                }
                HStack(spacing: 8) {
                    Text(item.workspaceName)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    Spacer(minLength: 0)
                    Text(item.messages == 1 ? "1 message" : "\(item.messages) messages")
                        .monospacedDigit()
                        .fixedSize()
                }
                .font(SBFont.small)
                .foregroundStyle(isActive ? SBTheme.inkSecondary : SBTheme.inkTertiary)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 9)
        .background {
            let shape = RoundedRectangle(cornerRadius: 8, style: .continuous)
            if isChecked {
                shape.fill(SBTheme.accentWash)
            } else if hovering && !isActive {
                shape.fill(SBTheme.wash)
            }
            if isActive {
                shape.fill(SBTheme.washStrong)
                    .matchedGeometryEffect(id: "active", in: namespace)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture(perform: onSelect)
        .onHover { hovering = $0 }
        .help([item.title, item.cwd, item.model ?? ""].filter { !$0.isEmpty }.joined(separator: "\n"))
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(isActive ? [.isButton, .isSelected] : .isButton)
        .accessibilityAction(.default, onSelect)
        .accessibilityAction(named: isChecked ? "Deselect" : "Select", onToggleCheck)
        .accessibilityLabel("\(item.title), \(item.harnessDisplayName), \(item.workspaceName), \(item.messages) messages")
    }
}

private struct SelectionTray: View {
    @ObservedObject var vm: BridgeViewModel

    var body: some View {
        VStack(spacing: 10) {
            HStack(spacing: 6) {
                Text("\(vm.checkedSessionIDs.count) selected")
                    .font(.system(size: 13, weight: .semibold).monospacedDigit())
                    .foregroundStyle(SBTheme.ink)
                    .contentTransition(.numericText())
                Spacer()
                Button("Select all") { withAnimation(SBMotion.move) { vm.selectAllFiltered() } }
                    .buttonStyle(SBButtonStyle(kind: .quiet))
                Button("Clear") { withAnimation(SBMotion.move) { vm.clearSelection() } }
                    .buttonStyle(SBButtonStyle(kind: .quiet))
            }
            HStack(spacing: 8) {
                if case .exportedFolder = vm.selection {} else {
                    Button { vm.showDeleteSheet = true } label: {
                        Image(systemName: "trash")
                    }
                    .buttonStyle(SBButtonStyle(large: true))
                    .help("Delete \(vm.checkedSessionIDs.count) selected sessions…")
                    .accessibilityLabel("Delete selected sessions")
                }
                Button { vm.showExportSheet = true } label: { Text("Export…").frame(maxWidth: .infinity) }
                    .buttonStyle(SBButtonStyle(large: true))
                Spacer(minLength: 0)
                Button { vm.showMigrateSheet = true } label: {
                    Text("Migrate \(vm.checkedSessionIDs.count)…").frame(maxWidth: .infinity)
                }
                .buttonStyle(SBButtonStyle(kind: .primary, large: true))
            }
        }
        .padding(14)
        .background { SBTheme.raised.shadow(color: .black.opacity(0.18), radius: 12, y: -2) }
    }
}

private struct FeedSkeleton: View {
    private let widths: [CGFloat] = [190, 150, 210, 130, 175, 200, 145, 185]

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            ForEach(widths.indices, id: \.self) { i in
                HStack(alignment: .top, spacing: 10) {
                    SkeletonBar(width: 24, height: 24, delay: Double(i) * 0.09)
                    VStack(alignment: .leading, spacing: 8) {
                        SkeletonBar(width: widths[i], height: 11, delay: Double(i) * 0.09)
                        SkeletonBar(width: widths[i] * 0.55, height: 9, delay: Double(i) * 0.09 + 0.06)
                    }
                    Spacer(minLength: 0)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 18)
        .padding(.top, 20)
        .accessibilityLabel("Reading sessions")
    }
}
