import AppKit
import SwiftUI

// MARK: - Buttons

struct SBButtonStyle: ButtonStyle {
    enum Kind { case primary, secondary, quiet, destructive }
    var kind: Kind = .secondary
    var large = false

    func makeBody(configuration: Configuration) -> some View {
        SBButtonBody(configuration: configuration, kind: kind, large: large)
    }
}

private struct SBButtonBody: View {
    let configuration: ButtonStyleConfiguration
    let kind: SBButtonStyle.Kind
    let large: Bool

    @Environment(\.isEnabled) private var isEnabled
    @Local private var hovering = false

    var body: some View {
        configuration.label
            .font(.system(size: large ? 13 : 12, weight: (kind == .primary || kind == .destructive) ? .semibold : .medium))
            .lineLimit(1)
            .fixedSize()
            .foregroundStyle((kind == .primary || kind == .destructive) ? Color.white : (kind == .quiet ? SBTheme.inkSecondary : SBTheme.ink))
            .padding(.horizontal, large ? 16 : 11)
            .frame(height: large ? 32 : 28)
            .background {
                RoundedRectangle(cornerRadius: 7, style: .continuous).fill(fill)
                if (kind == .primary || kind == .destructive) && hovering {
                    RoundedRectangle(cornerRadius: 7, style: .continuous).fill(Color.white.opacity(0.10))
                }
            }
            .contentShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
            .scaleEffect(configuration.isPressed ? 0.965 : 1)
            .opacity(isEnabled ? 1 : 0.45)
            .animation(SBMotion.quick, value: configuration.isPressed)
            .animation(SBMotion.quick, value: hovering)
            .onHover { hovering = $0 }
    }

    private var fill: Color {
        switch kind {
        case .primary: return SBTheme.accent
        case .destructive: return SBTheme.failure
        case .secondary: return hovering ? SBTheme.washStrong : SBTheme.wash
        case .quiet: return hovering ? SBTheme.wash : .clear
        }
    }
}

/// Square icon button with a hover wash.
struct IconButton: View {
    let icon: String
    let label: String
    var spinning = false
    let action: () -> Void

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Local private var hovering = false

    var body: some View {
        Button(action: action) {
            TimelineView(.animation(paused: !spinning || reduceMotion)) { timeline in
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .medium))
                    .rotationEffect(.degrees(spinning && !reduceMotion
                        ? timeline.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy: 1) * 360 : 0))
            }
            .foregroundStyle(hovering ? SBTheme.ink : SBTheme.inkSecondary)
            .frame(width: 28, height: 28)
            .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(hovering ? SBTheme.wash : .clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .animation(SBMotion.quick, value: hovering)
        .onHover { hovering = $0 }
        .help(label)
        .accessibilityLabel(label)
    }
}

/// Copies text and confirms in place.
struct CopyButton: View {
    let text: String
    let label: String

    @Local private var copied = false

    var body: some View {
        Button {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
            copied = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.4) { copied = false }
        } label: {
            Image(systemName: copied ? "checkmark" : "square.on.square")
                .font(.system(size: 11, weight: .medium))
                .contentTransition(.symbolEffect(.replace))
                .foregroundStyle(copied ? SBTheme.success : SBTheme.inkSecondary)
                .frame(width: 24, height: 24)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .animation(SBMotion.quick, value: copied)
        .help(label)
        .accessibilityLabel(copied ? "Copied" : label)
    }
}

// MARK: - Harness identity

struct HarnessGlyph: View {
    let harness: String
    var size: CGFloat = 24
    var filled = false

    var body: some View {
        let color = HarnessInfo.accentColor(for: harness)
        RoundedRectangle(cornerRadius: size * 0.28, style: .continuous)
            .fill(filled ? color : color.opacity(0.16))
            .overlay {
                Image(systemName: HarnessInfo.iconName(for: harness))
                    .font(.system(size: size * 0.46, weight: .semibold))
                    .foregroundStyle(filled ? SBTheme.canvas : color)
            }
            .frame(width: size, height: size)
            .accessibilityHidden(true)
    }
}

// MARK: - Sliding segmented control

struct SlidingSegments<Value: Hashable>: View {
    let options: [(value: Value, title: String)]
    @Binding var selection: Value

    @Namespace private var namespace

    var body: some View {
        HStack(spacing: 2) {
            ForEach(options, id: \.value) { option in
                let selected = option.value == selection
                Button {
                    withAnimation(SBMotion.move) { selection = option.value }
                } label: {
                    Text(option.title)
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(selected ? SBTheme.ink : SBTheme.inkSecondary)
                        .lineLimit(1)
                        .padding(.horizontal, 10)
                        .frame(maxWidth: .infinity)
                        .frame(height: 26)
                        .background {
                            if selected {
                                RoundedRectangle(cornerRadius: 6, style: .continuous)
                                    .fill(SBTheme.thumb)
                                    .shadow(color: .black.opacity(0.14), radius: 1.5, y: 1)
                                    .matchedGeometryEffect(id: "segment", in: namespace)
                            }
                        }
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(selected ? .isSelected : [])
            }
        }
        .padding(2)
        .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(SBTheme.wash))
    }
}

/// Label on the left, control on the right.
struct SettingRow<Control: View>: View {
    let title: String
    @ViewBuilder let control: Control

    var body: some View {
        HStack(spacing: 16) {
            Text(title)
                .font(SBFont.label)
                .foregroundStyle(SBTheme.ink)
            Spacer(minLength: 12)
            control
        }
        .frame(minHeight: 30)
    }
}

struct ToastBanner: View {
    let text: String

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "checkmark")
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(SBTheme.success)
            Text(text)
                .font(.system(size: 12.5, weight: .medium))
                .foregroundStyle(SBTheme.ink)
        }
        .padding(.horizontal, 14)
        .frame(height: 34)
        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.raised))
        .shadow(color: .black.opacity(0.22), radius: 14, y: 5)
        .accessibilityAddTraits(.updatesFrequently)
    }
}

/// Something failed: say what, and offer the way out.
struct FailureView: View {
    let title: String
    let message: String
    let retry: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title)
                .font(SBFont.heading)
                .foregroundStyle(SBTheme.ink)
            Text(message)
                .font(SBFont.small)
                .foregroundStyle(SBTheme.inkSecondary)
                .textSelection(.enabled)
                .lineLimit(8)
            Button("Try again", action: retry)
                .buttonStyle(SBButtonStyle())
        }
        .frame(maxWidth: 420, alignment: .leading)
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// Placeholder bar that breathes while content loads.
struct SkeletonBar: View {
    var width: CGFloat?
    var height: CGFloat = 10
    var delay: Double = 0

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Local private var bright = false

    var body: some View {
        RoundedRectangle(cornerRadius: height / 3, style: .continuous)
            .fill(SBTheme.washStrong)
            .frame(width: width, height: height)
            .opacity(bright ? 1 : 0.45)
            .onAppear {
                guard !reduceMotion else { return }
                withAnimation(.easeInOut(duration: 0.9).delay(delay).repeatForever(autoreverses: true)) { bright = true }
            }
    }
}
