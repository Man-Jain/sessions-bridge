import AppKit
import SwiftUI

enum SBTheme {
    static let accent = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.42, green: 0.50, blue: 1.00, alpha: 1.0)
            : NSColor(red: 0.31, green: 0.38, blue: 0.94, alpha: 1.0)
    })

    static let canvas = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.065, green: 0.072, blue: 0.092, alpha: 1.0)
            : NSColor(red: 0.965, green: 0.969, blue: 0.980, alpha: 1.0)
    })

    static let feedBackground = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.082, green: 0.090, blue: 0.114, alpha: 1.0)
            : NSColor(red: 0.982, green: 0.984, blue: 0.992, alpha: 1.0)
    })

    static let cardSurface = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.112, green: 0.122, blue: 0.152, alpha: 1.0)
            : NSColor(red: 1.0, green: 1.0, blue: 1.0, alpha: 1.0)
    })

    static let elevatedSurface = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.145, green: 0.158, blue: 0.196, alpha: 1.0)
            : NSColor(red: 0.945, green: 0.952, blue: 0.972, alpha: 1.0)
    })

    static let subtleFill = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor.white.withAlphaComponent(0.05)
            : NSColor.black.withAlphaComponent(0.035)
    })

    static let hoverFill = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor.white.withAlphaComponent(0.085)
            : NSColor.black.withAlphaComponent(0.055)
    })

    static let hairline = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor.white.withAlphaComponent(0.085)
            : NSColor.black.withAlphaComponent(0.075)
    })

    static let strongHairline = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor.white.withAlphaComponent(0.16)
            : NSColor.black.withAlphaComponent(0.14)
    })

    static let codeSurface = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.052, green: 0.058, blue: 0.076, alpha: 1.0)
            : NSColor(red: 0.955, green: 0.960, blue: 0.975, alpha: 1.0)
    })

    static let brandGradient = LinearGradient(
        colors: [
            Color(red: 0.36, green: 0.44, blue: 0.98),
            Color(red: 0.56, green: 0.38, blue: 0.96),
        ],
        startPoint: .topLeading,
        endPoint: .bottomTrailing
    )
}

enum SBFormat {
    private static let isoFractional: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    private static let isoBasic: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    private static let timeOnly: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        return f
    }()

    private static let monthDay: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "MMM d"
        return f
    }()

    private static let fullDate: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "MMM d, yyyy"
        return f
    }()

    static func parseDate(_ raw: String) -> Date? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        return isoFractional.date(from: trimmed) ?? isoBasic.date(from: trimmed)
    }

    static func relative(_ raw: String) -> String {
        guard let date = parseDate(raw) else {
            return raw.count >= 10 ? String(raw.prefix(10)) : raw
        }
        let now = Date()
        let delta = now.timeIntervalSince(date)
        if delta >= -60 && delta < 60 { return "Just now" }
        if delta >= 60 && delta < 3600 { return "\(Int(delta / 60))m ago" }
        let cal = Calendar.current
        if cal.isDateInToday(date) {
            return timeOnly.string(from: date)
        }
        if cal.isDateInYesterday(date) {
            return "Yesterday"
        }
        if delta >= 0 && delta < 6 * 86400 {
            let days = max(2, Int(delta / 86400))
            return "\(days)d ago"
        }
        if cal.isDate(date, equalTo: now, toGranularity: .year) {
            return monthDay.string(from: date)
        }
        return fullDate.string(from: date)
    }

    static func clock(_ raw: String) -> String {
        guard let date = parseDate(raw) else {
            return raw.count >= 16 ? String(raw.dropFirst(11).prefix(5)) : raw
        }
        return timeOnly.string(from: date)
    }
}

struct VisualEffectBlur: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .sidebar
    var blendingMode: NSVisualEffectView.BlendingMode = .behindWindow

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = material
        view.blendingMode = blendingMode
        view.state = .followsWindowActiveState
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.blendingMode = blendingMode
    }
}

final class HoverTracker: ObservableObject {
    @Published var isHovered = false
}

final class CopyFeedbackTracker: ObservableObject {
    @Published var copied = false

    func trigger(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        copied = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            self?.copied = false
        }
    }
}
