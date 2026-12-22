import AppKit
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }
}

@main
struct SessionsBridgeApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate

    var body: some Scene {
        WindowGroup("Sessions Bridge") {
            ContentView()
                .frame(minWidth: 1020, minHeight: 640)
        }
        .defaultSize(width: 1240, height: 800)
        .windowStyle(.automatic)
        .windowToolbarStyle(.unified(showsTitle: true))
    }
}
