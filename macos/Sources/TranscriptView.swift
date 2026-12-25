import AppKit
import SwiftUI

struct DetailPaneView: View {
    @ObservedObject var vm: BridgeViewModel

    var body: some View {
        ZStack {
            if let active = vm.activeSession {
                VStack(spacing: 0) {
                    DetailHeader(vm: vm, session: active)
                    Rectangle().fill(SBTheme.hairline).frame(height: 1)
                    transcript(active)
                }
                .background(SBTheme.canvas)
                .transition(.opacity)
            } else {
                WelcomeView(
                    isLoading: vm.isRefreshing,
                    title: vm.isRefreshing ? "Reading your sessions" : "Nothing open",
                    message: vm.isRefreshing
                        ? "Collecting conversations from every coding agent on this Mac. Nothing leaves it."
                        : "Pick a session to read it, or select several to export or migrate them together."
                )
                .transition(.opacity)
            }
        }
        .animation(SBMotion.swap, value: vm.activeSession == nil)
    }

    @ViewBuilder
    private func transcript(_ active: SessionSummary) -> some View {
        ZStack {
            if let error = vm.detailError {
                FailureView(title: "Couldn't open this session", message: error) { vm.reloadDetail() }
            } else if vm.sessionDetail == nil {
                TranscriptSkeleton().transition(.arrive)
            } else if vm.transcript.items.isEmpty {
                Text("Nothing to show with the current filters.")
                    .font(SBFont.body)
                    .foregroundStyle(SBTheme.inkSecondary)
            } else {
                TranscriptScroll(transcript: vm.transcript, harness: active.harness)
                    .id(active.id)
                    .transition(.arrive)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .animation(SBMotion.swap, value: vm.sessionDetail?.id)
    }
}

private struct DetailHeader: View {
    @ObservedObject var vm: BridgeViewModel
    let session: SessionSummary

    @Local private var showingFilters = false

    var body: some View {
        HStack(alignment: .top, spacing: 20) {
            VStack(alignment: .leading, spacing: 7) {
                Text(session.title.isEmpty ? "Untitled session" : session.title)
                    .font(SBFont.title)
                    .foregroundStyle(SBTheme.ink)
                    .lineLimit(2)
                    .textSelection(.enabled)
                    .help(session.title)
                    .accessibilityAddTraits(.isHeader)
                HStack(spacing: 14) {
                    HStack(spacing: 5) {
                        Image(systemName: HarnessInfo.iconName(for: session.harness))
                            .font(.system(size: 11, weight: .semibold))
                        Text(session.harnessDisplayName).fontWeight(.medium)
                    }
                    .foregroundStyle(HarnessInfo.accentColor(for: session.harness))
                    if !session.cwd.isEmpty {
                        Button(session.workspaceName) {
                            NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: session.cwd)
                        }
                        .buttonStyle(.plain)
                        .help("Show \(session.cwd) in Finder")
                    }
                    if let model = session.model, !model.isEmpty { Text(model) }
                    Text(session.shortDate)
                }
                .font(.system(size: 12))
                .foregroundStyle(SBTheme.inkSecondary)
                .lineLimit(1)
            }
            .id(session.id)
            .transition(.arrive)

            Spacer(minLength: 0)

            HStack(spacing: 6) {
                IconButton(icon: "line.3.horizontal.decrease", label: "Choose what to show") { showingFilters.toggle() }
                    .popover(isPresented: $showingFilters, arrowEdge: .bottom) { filters }
                IconButton(icon: "square.on.square", label: "Copy as Markdown (⇧⌘C)") { vm.copyTranscript() }
                    .disabled(vm.sessionDetail == nil)
                if vm.checkedSessionIDs.isEmpty {
                    if case .exportedFolder = vm.selection {} else {
                        IconButton(icon: "trash", label: "Delete session…") { vm.showDeleteSheet = true }
                    }
                    Button("Export…") { vm.showExportSheet = true }
                        .buttonStyle(SBButtonStyle())
                        .help("Export this session (⌘E)")
                    Button("Migrate…") { vm.showMigrateSheet = true }
                        .buttonStyle(SBButtonStyle(kind: .primary))
                        .help("Continue this session in another agent (⌘M)")
                }
            }
        }
        .animation(SBMotion.swap, value: session.id)
        .padding(.leading, 28)
        .padding(.trailing, 16)
        .padding(.top, 14)
        .padding(.bottom, 13)
    }

    private var filters: some View {
        VStack(alignment: .leading, spacing: 10) {
            Toggle("Tool calls", isOn: $vm.includeTools)
            Toggle("Reasoning", isOn: $vm.includeReasoning)
            Toggle("System messages", isOn: $vm.includeDeveloper)
            Divider()
            Button("Copy session ID") {
                vm.copy(session.session_id, message: "Session ID copied")
                showingFilters = false
            }
            .buttonStyle(.plain)
        }
        .toggleStyle(.checkbox)
        .font(SBFont.label)
        .tint(SBTheme.accent)
        .padding(16)
        .onChange(of: vm.includeDeveloper) { _, _ in vm.reloadDetail() }
    }
}

// MARK: - Transcript

/// Which item is at the top of the viewport. Observed only by the rail, so
/// scrolling never re-evaluates the transcript itself.
@MainActor
private final class ScrollTracker: ObservableObject {
    @Published private(set) var top: Int?
    /// Loaded items that start above the reading line. Ids grow down the page, so the largest is current.
    private var above: Set<Int> = []

    func report(_ id: Int, isAbove: Bool) {
        if isAbove { above.insert(id) } else { above.remove(id) }
        let next = above.max()
        if next != top { top = next }
    }
}

private struct ScrollReporter: View {
    let id: Int
    let tracker: ScrollTracker

    var body: some View {
        GeometryReader { geo in
            let isAbove = geo.frame(in: .named("transcript")).minY < 90
            Color.clear
                .onChange(of: isAbove, initial: true) { _, now in tracker.report(id, isAbove: now) }
                .onDisappear { tracker.report(id, isAbove: false) }
        }
    }
}

private struct TranscriptScroll: View {
    let transcript: Transcript
    let harness: String

    @StateObject private var tracker = ScrollTracker()

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(transcript.items) { item in
                        TranscriptItemView(item: item, harness: harness)
                            .frame(maxWidth: 720, alignment: .leading)
                            .frame(maxWidth: .infinity)
                            .background { ScrollReporter(id: item.id, tracker: tracker) }
                            .id(item.id)
                    }
                }
                .padding(.leading, 36)
                .padding(.trailing, 60)
                .padding(.top, 20)
                .padding(.bottom, 48)
            }
            .coordinateSpace(name: "transcript")
            .overlay(alignment: .trailing) {
                if transcript.waypoints.count > 1 {
                    PromptRail(waypoints: transcript.waypoints, tracker: tracker) { id in
                        proxy.scrollTo(id, anchor: .top)
                    }
                }
            }
        }
    }
}

/// One tick per prompt. Point at it to read them, click to jump.
private struct PromptRail: View {
    let waypoints: [Waypoint]
    @ObservedObject var tracker: ScrollTracker
    let jump: (Int) -> Void

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Local private var pointerY: CGFloat?

    var body: some View {
        GeometryReader { geo in
            let available = max(60, geo.size.height - 80)
            let spacing = min(14, max(5, available / CGFloat(waypoints.count)))
            // When prompts outnumber the room, each tick stands for a run of them.
            let count = min(waypoints.count, max(2, Int(available / spacing)))
            let height = CGFloat(count) * spacing
            let top = (geo.size.height - height) / 2
            let current = tick(forItem: tracker.top ?? 0, count: count)
            let hovered = pointerY.map { min(count - 1, max(0, Int($0 / spacing))) }

            ZStack(alignment: .topTrailing) {
                Canvas { context, size in
                    for i in 0..<count {
                        let y = (CGFloat(i) + 0.5) * spacing
                        let pull = pointerY.map { max(0, 1 - abs($0 - y) / 44) } ?? 0
                        let width = 9 + 13 * pull * pull * (3 - 2 * pull)
                        let isCurrent = i == current
                        let rect = CGRect(x: size.width - 20 - width, y: y - 1, width: width, height: 2)
                        context.fill(
                            Path(roundedRect: rect, cornerRadius: 1),
                            with: .color(isCurrent ? SBTheme.accentText : SBTheme.inkTertiary.opacity(i == hovered ? 1 : 0.5))
                        )
                    }
                }
                .frame(width: 52, height: height)
                .contentShape(Rectangle())
                .onContinuousHover { phase in
                    if case .active(let point) = phase { pointerY = point.y } else { pointerY = nil }
                }
                .onTapGesture { point in
                    jump(waypoint(at: min(count - 1, max(0, Int(point.y / spacing))), count: count).id)
                }
                .offset(y: top)

                if let hovered {
                    Text(waypoint(at: hovered, count: count).preview)
                        .font(SBFont.small)
                        .lineLimit(3)
                        .foregroundStyle(SBTheme.ink)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 9)
                        .frame(maxWidth: 280, alignment: .leading)
                        .fixedSize(horizontal: false, vertical: true)
                        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.raised))
                        .shadow(color: .black.opacity(0.2), radius: 12, y: 4)
                        .alignmentGuide(.top) { d in d.height / 2 }
                        .offset(x: -56, y: top + (CGFloat(hovered) + 0.5) * spacing)
                        .animation(reduceMotion ? nil : .spring(response: 0.22, dampingFraction: 0.9), value: hovered)
                        .allowsHitTesting(false)
                        .transition(.opacity)
                }
            }
            .frame(maxWidth: .infinity, alignment: .topTrailing)
            .animation(SBMotion.quick, value: pointerY == nil)
        }
        .frame(width: 340)
        .accessibilityElement()
        .accessibilityLabel("Jump between prompts")
        .accessibilityValue("\(currentPrompt + 1) of \(waypoints.count)")
        .accessibilityAdjustableAction { direction in
            let next = direction == .increment ? currentPrompt + 1 : currentPrompt - 1
            if waypoints.indices.contains(next) { jump(waypoints[next].id) }
        }
    }

    private var currentPrompt: Int {
        prompt(forItem: tracker.top ?? 0)
    }

    private func prompt(forItem id: Int) -> Int {
        max(0, (waypoints.firstIndex { $0.id > id } ?? waypoints.count) - 1)
    }

    private func tick(forItem id: Int, count: Int) -> Int {
        min(count - 1, prompt(forItem: id) * count / waypoints.count)
    }

    private func waypoint(at tick: Int, count: Int) -> Waypoint {
        // Rounded up, so a jump lands on a prompt that maps back to the same tick.
        waypoints[min(waypoints.count - 1, (tick * waypoints.count + count - 1) / count)]
    }
}

private struct TranscriptItemView: View {
    let item: TranscriptItem
    let harness: String

    var body: some View {
        switch item.kind {
        case .prompt(let msg):
            PromptView(msg: msg).padding(.top, 22).padding(.bottom, 20)
        case .speaker(let model, let timestamp):
            HStack(spacing: 8) {
                HarnessGlyph(harness: harness, size: 20)
                Text(model.flatMap { $0.isEmpty ? nil : $0 } ?? HarnessInfo.displayName(for: harness))
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(SBTheme.inkSecondary)
                if !timestamp.isEmpty {
                    Text(SBFormat.clock(timestamp))
                        .font(SBFont.small.monospacedDigit())
                        .foregroundStyle(SBTheme.inkTertiary)
                        .help(timestamp)
                }
            }
            .padding(.bottom, 10)
        case .reply(let msg):
            ReplyView(msg: msg).padding(.bottom, 14)
        case .steps(let steps):
            StepsView(steps: steps).padding(.bottom, 12)
        case .notice(let msg):
            NoticeView(msg: msg).padding(.vertical, 8)
        }
    }
}

private struct PromptView: View {
    let msg: ChatMessageDTO

    @Local private var hovering = false
    @Local private var expanded = false

    var body: some View {
        let isLong = msg.text.count > 1600
        VStack(alignment: .leading, spacing: 8) {
            MarkdownView(source: isLong && !expanded ? String(msg.text.prefix(1200)) + "…" : msg.text)
            if isLong {
                Button(expanded ? "Show less" : "Show full prompt") {
                    withAnimation(SBMotion.swap) { expanded.toggle() }
                }
                .buttonStyle(SBButtonStyle())
            }
        }
        .padding(.leading, 18)
        .padding(.trailing, 40)
        .padding(.vertical, 14)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(SBTheme.wash))
        .overlay(alignment: .topTrailing) {
            CopyButton(text: msg.text, label: "Copy prompt")
                .opacity(hovering ? 1 : 0)
                .padding(9)
        }
        .overlay(alignment: .bottomTrailing) {
            if hovering, !msg.timestamp.isEmpty {
                Text(SBFormat.clock(msg.timestamp))
                    .font(SBFont.small.monospacedDigit())
                    .foregroundStyle(SBTheme.inkTertiary)
                    .offset(y: 18)
            }
        }
        .animation(SBMotion.quick, value: hovering)
        .onHover { hovering = $0 }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Your prompt")
    }
}

private struct ReplyView: View {
    let msg: ChatMessageDTO

    @Local private var hovering = false

    var body: some View {
        MarkdownView(source: msg.text)
            .overlay(alignment: .topTrailing) {
                CopyButton(text: msg.text, label: "Copy reply")
                    .background(RoundedRectangle(cornerRadius: 6).fill(SBTheme.canvas))
                    .opacity(hovering ? 1 : 0)
                    .offset(x: 26, y: -3)
            }
            .contentShape(Rectangle())
            .animation(SBMotion.quick, value: hovering)
            .onHover { hovering = $0 }
    }
}

private struct NoticeView: View {
    let msg: ChatMessageDTO

    @Local private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            DisclosureRow(title: "System message", detail: String(msg.text.prefix(120)).replacingOccurrences(of: "\n", with: " "), expanded: $expanded)
            if expanded {
                MarkdownView(source: msg.text).padding(.leading, 20)
            }
        }
    }
}

private struct DisclosureRow: View {
    let title: String
    let detail: String
    @Binding var expanded: Bool

    @Local private var hovering = false

    var body: some View {
        Button {
            withAnimation(SBMotion.swap) { expanded.toggle() }
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "chevron.right")
                    .font(.system(size: 9, weight: .bold))
                    .rotationEffect(.degrees(expanded ? 90 : 0))
                    .frame(width: 12)
                Text(title).fontWeight(.medium).fixedSize()
                Text(detail)
                    .foregroundStyle(SBTheme.inkTertiary)
                    .lineLimit(1)
                Spacer(minLength: 0)
            }
            .font(.system(size: 12.5))
            .foregroundStyle(hovering ? SBTheme.ink : SBTheme.inkSecondary)
            .padding(.vertical, 5)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .accessibilityLabel("\(title), \(detail)")
        .accessibilityValue(expanded ? "Expanded" : "Collapsed")
    }
}

/// A run of tool calls and reasoning, folded to a line until someone wants it.
private struct StepsView: View {
    let steps: [TranscriptStep]

    @Local private var expanded = false
    @Local private var shown = 40

    private var summary: String {
        var counts: [String: Int] = [:]
        var order: [String] = []
        for step in steps {
            // "mcp__server__tool" reads as "tool" here; the expanded row keeps the full name.
            let name = step.name.components(separatedBy: "__").last ?? step.name
            if counts[name] == nil { order.append(name) }
            counts[name, default: 0] += 1
        }
        return order.sorted { counts[$0]! > counts[$1]! }
            .prefix(4)
            .map { counts[$0]! > 1 ? "\($0) ×\(counts[$0]!)" : $0 }
            .joined(separator: ", ")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            DisclosureRow(
                title: steps.count == 1 ? "1 step" : "\(steps.count) steps",
                detail: summary,
                expanded: $expanded
            )
            if expanded {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(steps.prefix(shown)) { StepRow(step: $0) }
                    if steps.count > shown {
                        Button("Show \(min(100, steps.count - shown)) more of \(steps.count - shown)") { shown += 100 }
                            .buttonStyle(SBButtonStyle(kind: .quiet))
                            .padding(.top, 4)
                    }
                }
                .padding(.leading, 14)
                .overlay(alignment: .leading) {
                    Rectangle().fill(SBTheme.hairline).frame(width: 1).padding(.leading, 5.5)
                }
                .padding(.bottom, 6)
                .transition(.opacity)
            }
        }
    }
}

private struct StepRow: View {
    let step: TranscriptStep

    @Local private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            DisclosureRow(title: step.name, detail: step.preview, expanded: $expanded)
            if expanded {
                VStack(alignment: .leading, spacing: 8) {
                    if step.isReasoning {
                        MarkdownView(source: step.input)
                    } else {
                        if !step.input.isEmpty { StepPayload(title: "Input", text: step.readableInput) }
                        if !step.output.isEmpty { StepPayload(title: "Output", text: step.output) }
                        if step.input.isEmpty && step.output.isEmpty {
                            Text("No details were recorded.")
                                .font(SBFont.small)
                                .foregroundStyle(SBTheme.inkTertiary)
                        }
                    }
                }
                .padding(.leading, 20)
                .padding(.bottom, 8)
                .transition(.opacity)
            }
        }
    }
}

private struct StepPayload: View {
    let title: String
    let text: String

    private static let limit = 6000

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            CodeBlock(language: title, code: String(text.prefix(Self.limit)), fullText: text)
            if text.count > Self.limit {
                Text("Showing the first \(Self.limit) of \(text.count) characters.")
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.inkTertiary)
            }
        }
    }
}

private struct TranscriptSkeleton: View {
    @Local private var visible = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            SkeletonBar(height: 64).padding(.bottom, 14)
            ForEach([0.94, 0.88, 0.97, 0.6], id: \.self) { fraction in
                GeometryReader { geo in SkeletonBar(width: geo.size.width * fraction, height: 11, delay: fraction / 4) }
                    .frame(height: 11)
            }
        }
        .frame(maxWidth: 720)
        .padding(.leading, 36)
        .padding(.trailing, 52)
        .padding(.top, 42)
        .frame(maxHeight: .infinity, alignment: .top)
        .opacity(visible ? 1 : 0)
        .onAppear {
            // Most sessions open faster than this, and should not flash a placeholder.
            withAnimation(SBMotion.swap.delay(0.25)) { visible = true }
        }
        .accessibilityLabel("Opening session")
    }
}
