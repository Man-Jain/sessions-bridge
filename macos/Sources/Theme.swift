import AppKit
import SwiftUI

/// `@State` is a macro in current SDKs and its plugin ships only with full Xcode.
/// The alias resolves to the underlying property wrapper, so the app keeps
/// building with the Command Line Tools alone.
typealias Local = SwiftUI.State

/// Palette: fog and bay water for the neutrals, International Orange (the paint
/// on suspension bridges) reserved for selection and the primary action.
enum SBTheme {
    static func dynamic(_ light: UInt32, _ dark: UInt32, _ lightAlpha: Double = 1, _ darkAlpha: Double = 1) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            let isDark = appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            let hex = isDark ? dark : light
            return NSColor(
                srgbRed: CGFloat((hex >> 16) & 0xFF) / 255,
                green: CGFloat((hex >> 8) & 0xFF) / 255,
                blue: CGFloat(hex & 0xFF) / 255,
                alpha: isDark ? darkAlpha : lightAlpha
            )
        })
    }

    // Surfaces, back to front
    static let sidebar = dynamic(0xE1E9E7, 0x0F1817)
    static let feed = dynamic(0xF0F4F3, 0x142020)
    static let canvas = dynamic(0xFBFCFC, 0x192726)
    static let raised = dynamic(0xFFFFFF, 0x243534)
    /// The moving part of a segmented control.
    static let thumb = dynamic(0xFFFFFF, 0x3C524F)
    static let code = dynamic(0xEFF3F2, 0x121D1C)

    // Ink
    static let ink = dynamic(0x13211F, 0xE9F0EE)
    static let inkSecondary = dynamic(0x4A5C59, 0xA9BAB6)
    static let inkTertiary = dynamic(0x61736F, 0x869994)

    // Lines and washes
    static let hairline = dynamic(0x13211F, 0xFFFFFF, 0.11, 0.09)
    static let wash = dynamic(0x13211F, 0xFFFFFF, 0.05, 0.055)
    static let washStrong = dynamic(0x13211F, 0xFFFFFF, 0.09, 0.10)

    // International Orange
    static let accent = dynamic(0xC4361A, 0xCF4527)
    static let accentText = dynamic(0xB43016, 0xFF8A6B)
    static let accentWash = dynamic(0xC4361A, 0xFF7350, 0.10, 0.15)

    static let link = dynamic(0x0B6666, 0x7FCDC7)
    static let success = dynamic(0x1B7A54, 0x55C796)
    static let warning = dynamic(0x8A6100, 0xE8BD4E)
    static let failure = dynamic(0xA81548, 0xFF82A6)
}

enum SBFont {
    static let display = Font.system(size: 22, weight: .semibold).width(.expanded)
    static let title = Font.system(size: 17, weight: .semibold).width(.expanded)
    static let heading = Font.system(size: 13, weight: .semibold).width(.expanded)
    static let body = Font.system(size: 14)
    static let label = Font.system(size: 13)
    static let small = Font.system(size: 11.5)
    static let mono = Font.system(size: 12, design: .monospaced)
}

enum SBMotion {
    /// Things that travel: selection, trays, segments.
    static let move = Animation.spring(response: 0.34, dampingFraction: 0.84)
    /// Direct feedback under the pointer.
    static let quick = Animation.easeOut(duration: 0.14)
    /// Content replacing content.
    static let swap = Animation.easeOut(duration: 0.24)
}

extension AnyTransition {
    /// New text fades up into place; the old text leaves at once, so two titles never overlap.
    static var arrive: AnyTransition {
        .asymmetric(insertion: .opacity.combined(with: .offset(y: 6)), removal: .identity)
    }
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
        if let date = isoFractional.date(from: trimmed) ?? isoBasic.date(from: trimmed) {
            return date
        }
        // Python isoformat() emits microseconds, which the strict parsers may reject.
        let plain = trimmed.replacingOccurrences(of: #"\.\d+"#, with: "", options: .regularExpression)
        return isoBasic.date(from: plain)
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

    private static let monthOnly: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "LLLL"
        return f
    }()

    private static let monthYear: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "LLLL yyyy"
        return f
    }()

    /// Heading for the date group a session belongs to.
    static func dayGroup(_ raw: String, now: Date = Date()) -> String {
        guard let date = parseDate(raw) else { return "Undated" }
        let cal = Calendar.current
        if cal.isDateInToday(date) || date > now { return "Today" }
        if cal.isDateInYesterday(date) { return "Yesterday" }
        if now.timeIntervalSince(date) < 7 * 86400 { return "Last 7 days" }
        if cal.isDate(date, equalTo: now, toGranularity: .year) { return monthOnly.string(from: date) }
        return monthYear.string(from: date)
    }

    /// Row timestamp. The group heading already says "Yesterday", so show the time there.
    static func rowTime(_ raw: String) -> String {
        guard let date = parseDate(raw) else { return relative(raw) }
        return Calendar.current.isDateInYesterday(date) ? timeOnly.string(from: date) : relative(raw)
    }

    static func clock(_ raw: String) -> String {
        guard let date = parseDate(raw) else {
            return raw.count >= 16 ? String(raw.dropFirst(11).prefix(5)) : raw
        }
        return timeOnly.string(from: date)
    }
}

