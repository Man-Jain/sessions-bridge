import AppKit
import SwiftUI

struct ContentView: View {
    @ObservedObject var vm: BridgeViewModel
    @AppStorage(AppearanceChoice.key) private var appearance = AppearanceChoice.system.rawValue

    var body: some View {
        HStack(spacing: 0) {
            SidebarView(vm: vm)
                .frame(width: 224)
            SessionFeedView(vm: vm)
                .frame(width: vm.feedWidth)
            DetailPaneView(vm: vm)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .overlay(alignment: .leading) {
                    PaneDragHandle(width: $vm.feedWidth, minWidth: 290, maxWidth: 480)
                }
                .overlay(alignment: .bottom) {
                    if let banner = vm.statusBanner {
                        ToastBanner(text: banner)
                            .padding(.bottom, 22)
                            .transition(.move(edge: .bottom).combined(with: .opacity))
                    }
                }
        }
        .background(SBTheme.canvas)
        .ignoresSafeArea(.all, edges: .top)
        .background {
            Button("") { vm.requestSearchFocus() }
                .keyboardShortcut("k", modifiers: .command)
                .opacity(0)
                .accessibilityHidden(true)
        }
        .task {
            await vm.refreshAll()
            await vm.updater.checkOnLaunchIfNeeded()
        }
        .onChange(of: appearance) { _, _ in AppearanceChoice.current.apply() }
        .sheet(isPresented: $vm.showExportSheet) {
            ExportSheet(vm: vm) { vm.showExportSheet = false }
        }
        .sheet(isPresented: $vm.showMigrateSheet) {
            MigrateSheet(vm: vm) { vm.showMigrateSheet = false }
        }
        .sheet(isPresented: $vm.showDeleteSheet) {
            DeleteSheet(vm: vm) { vm.showDeleteSheet = false }
        }
        .sheet(isPresented: $vm.showUpdateSheet) {
            UpdateSheet(updater: vm.updater) { vm.showUpdateSheet = false }
        }
        .alert("Couldn't check your coding agents", isPresented: Binding(
            get: { vm.errorMessage != nil },
            set: { if !$0 { vm.errorMessage = nil } }
        )) {
            Button("OK", role: .cancel) { vm.errorMessage = nil }
        } message: {
            Text(vm.errorMessage ?? "")
        }
    }
}

struct PaneDragHandle: View {
    @Binding var width: CGFloat
    let minWidth: CGFloat
    let maxWidth: CGFloat

    @Local private var startWidth: CGFloat?
    @Local private var hovering = false

    var body: some View {
        let active = hovering || startWidth != nil
        Rectangle()
            .fill(active ? SBTheme.accent : SBTheme.hairline)
            .frame(width: active ? 2 : 1)
            .frame(width: 9, alignment: .leading)
            .contentShape(Rectangle())
            .animation(SBMotion.quick, value: active)
            .onHover { inside in
                hovering = inside
                if inside {
                    NSCursor.resizeLeftRight.set()
                } else if startWidth == nil {
                    NSCursor.arrow.set()
                }
            }
            .gesture(
                DragGesture(minimumDistance: 1, coordinateSpace: .global)
                    .onChanged { value in
                        let base = startWidth ?? width
                        startWidth = base
                        width = min(maxWidth, max(minWidth, base + value.translation.width))
                    }
                    .onEnded { _ in
                        startWidth = nil
                        if !hovering { NSCursor.arrow.set() }
                    }
            )
            .accessibilityHidden(true)
    }
}
