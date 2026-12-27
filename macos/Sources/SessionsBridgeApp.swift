import AppKit
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
        AppearanceChoice.current.apply()
        DispatchQueue.main.async {
            for window in NSApp.windows {
                window.titlebarAppearsTransparent = true
                // Arrow keys should move through sessions, not sit in the search field.
                window.makeFirstResponder(nil)
            }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }
}

enum AppearanceChoice: String, CaseIterable {
    case system = "Match System"
    case light = "Light"
    case dark = "Dark"

    static let key = "appearance"

    static var current: AppearanceChoice {
        AppearanceChoice(rawValue: UserDefaults.standard.string(forKey: key) ?? "") ?? .system
    }

    func apply() {
        switch self {
        case .system: NSApp.appearance = nil
        case .light: NSApp.appearance = NSAppearance(named: .aqua)
        case .dark: NSApp.appearance = NSAppearance(named: .darkAqua)
        }
    }
}

@main
struct SessionsBridgeApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate
    @StateObject private var vm = BridgeViewModel()

    var body: some Scene {
        // New Window is removed from the menu, so this stays a single window.
        WindowGroup("Sessions Bridge") {
            ContentView(vm: vm)
                .frame(minWidth: 1060, minHeight: 660)
        }
        .defaultSize(width: 1280, height: 820)
        .windowStyle(.hiddenTitleBar)
        .windowToolbarStyle(.unifiedCompact(showsTitle: false))
        .commands { BridgeCommands(vm: vm) }
    }
}

struct BridgeCommands: Commands {
    @ObservedObject var vm: BridgeViewModel
    @AppStorage(AppearanceChoice.key) private var appearance = AppearanceChoice.system.rawValue

    private var sheetOpen: Bool { vm.showExportSheet || vm.showMigrateSheet || vm.showDeleteSheet || vm.showUpdateSheet }

    var body: some Commands {
        CommandGroup(after: .appInfo) {
            Button("Check for Updates…") {
                vm.showUpdateSheet = true
                Task { await vm.updater.checkForUpdates(silent: false) }
            }
            .disabled(sheetOpen)
        }
        CommandGroup(replacing: .newItem) {
            Button("Open Exported Folder…") { vm.pickExportedFolder() }
                .keyboardShortcut("o")
                .disabled(sheetOpen)
        }
        CommandMenu("Session") {
            Button("Migrate…") { vm.showMigrateSheet = true }
                .keyboardShortcut("m")
                .disabled(vm.targetSessionsCount == 0 || sheetOpen)
            Button("Export…") { vm.showExportSheet = true }
                .keyboardShortcut("e")
                .disabled(vm.targetSessionsCount == 0 || sheetOpen)
            Button("Copy as Markdown") { vm.copyTranscript() }
                .keyboardShortcut("c", modifiers: [.command, .shift])
                .disabled(vm.sessionDetail == nil)
            Divider()
            Button("Next Session") { vm.step(by: 1) }
                .keyboardShortcut(.downArrow, modifiers: [.command, .option])
                .disabled(sheetOpen)
            Button("Previous Session") { vm.step(by: -1) }
                .keyboardShortcut(.upArrow, modifiers: [.command, .option])
                .disabled(sheetOpen)
            Button("Select All Sessions") { withAnimation(SBMotion.move) { vm.selectAllFiltered() } }
                .keyboardShortcut("a", modifiers: [.command, .shift])
                .disabled(vm.filteredSessions.isEmpty || sheetOpen)
            Button("Clear Selection") { withAnimation(SBMotion.move) { vm.clearSelection() } }
                .disabled(vm.checkedSessionIDs.isEmpty || sheetOpen)
            Divider()
            Button("Find") { vm.requestSearchFocus() }
                .keyboardShortcut("f")
                .disabled(sheetOpen)
            Button("Refresh") { Task { await vm.refreshAll() } }
                .keyboardShortcut("r")
                .disabled(vm.isRefreshing || sheetOpen)
        }
        CommandGroup(before: .toolbar) {
            Picker("Appearance", selection: $appearance) {
                ForEach(AppearanceChoice.allCases, id: \.rawValue) { Text($0.rawValue).tag($0.rawValue) }
            }
        }
    }
}
