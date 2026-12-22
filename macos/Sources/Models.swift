import Foundation
import SwiftUI

struct HarnessInfo: Codable, Identifiable, Hashable {
    let name: String
    let display_name: String
    let installed: Bool
    let can_read: Bool
    let can_write: Bool
    let session_count: Int?
    let binary: String?
    let locations: [String]

    var id: String { name }

    var shortName: String {
        switch name {
        case "codex": return "Codex"
        case "claude": return "Claude Code"
        case "antigravity": return "Antigravity"
        case "t3": return "T3 Code"
        case "pi": return "Pi"
        case "cursor": return "Cursor"
        case "gemini-cli": return "Gemini CLI"
        case "opencode": return "OpenCode"
        default: return name.capitalized
        }
    }

    var iconName: String {
        switch name {
        case "codex": return "terminal"
        case "claude": return "sparkles"
        case "antigravity": return "atom"
        case "t3": return "square.stack.3d.up"
        case "pi": return "cpu"
        case "cursor": return "cursorarrow.rays"
        case "gemini-cli": return "wand.and.stars"
        case "opencode": return "chevron.left.forwardslash.chevron.right"
        default: return "bubble.left.and.bubble.right"
        }
    }

    static func accentColor(for harness: String) -> Color {
        switch harness {
        case "codex": return Color(red: 0.16, green: 0.78, blue: 0.54)
        case "claude": return Color(red: 0.94, green: 0.45, blue: 0.48)
        case "antigravity": return Color(red: 0.68, green: 0.48, blue: 0.98)
        case "t3": return Color(red: 0.30, green: 0.62, blue: 0.98)
        case "pi": return Color(red: 0.18, green: 0.80, blue: 0.76)
        case "cursor": return Color(red: 0.96, green: 0.72, blue: 0.22)
        case "gemini-cli": return Color(red: 0.38, green: 0.72, blue: 0.98)
        case "opencode": return Color(red: 0.58, green: 0.64, blue: 0.96)
        default: return Color.accentColor
        }
    }
}

struct SessionSummary: Codable, Identifiable, Hashable {
    let harness: String
    let session_id: String
    let updated_at: String
    let created_at: String
    let messages: Int
    let cwd: String
    let model: String?
    let title: String
    let files: Int

    var id: String { "\(harness)::\(session_id)" }

    var workspaceName: String {
        if cwd.isEmpty { return "No workspace" }
        let url = URL(fileURLWithPath: cwd)
        return url.lastPathComponent.isEmpty ? cwd : url.lastPathComponent
    }

    var shortDate: String {
        guard updated_at.count >= 16 else { return updated_at }
        let datePart = String(updated_at.prefix(10))
        let timePart = String(updated_at.dropFirst(11).prefix(5))
        return "\(datePart) · \(timePart)"
    }
}

struct ToolEventDTO: Codable, Identifiable, Hashable {
    let kind: String
    let name: String
    let call_id: String
    let content: String
    let timestamp: String

    var id: String { "\(kind)-\(name)-\(call_id)-\(timestamp)-\(content.prefix(24))" }
}

struct ChatMessageDTO: Codable, Identifiable, Hashable {
    let role: String
    let timestamp: String
    let text: String
    let phase: String?
    let model: String?
    let images: [String]?
    let reasoning: [String]?
    let tools: [ToolEventDTO]?

    var id: String { "\(role)-\(timestamp)-\(text.prefix(32))" }
}

struct SessionDetail: Codable, Identifiable {
    let session_id: String
    let source_harness: String
    let title: String
    let created_at: String
    let updated_at: String
    let cwd: String
    let model: String?
    let model_provider: String?
    let messages: [ChatMessageDTO]

    var id: String { "\(source_harness)::\(session_id)" }

    func toMarkdown() -> String {
        var lines: [String] = [
            "# \(title)",
            "",
            "- **Harness**: `\(source_harness)`",
            "- **Session ID**: `\(session_id)`",
            "- **Updated**: `\(updated_at)`",
        ]
        if !cwd.isEmpty {
            lines.append("- **Workspace**: `\(cwd)`")
        }
        if let model, !model.isEmpty {
            lines.append("- **Model**: `\(model)`")
        }
        lines.append("")
        lines.append("---")
        lines.append("")
        for msg in messages {
            lines.append("## \(msg.role.capitalized)\(msg.timestamp.isEmpty ? "" : " (\(msg.timestamp))")")
            lines.append("")
            lines.append(msg.text)
            lines.append("")
        }
        return lines.joined(separator: "\n")
    }
}

struct ExportItemDTO: Codable {
    let session_id: String
    let source_harness: String
    let title: String
    let message_count: Int
    let files: [String]
}

struct ExportResponse: Codable {
    let output_dir: String
    let count: Int
    let exported: [ExportItemDTO]
}

struct ImportResultDTO: Codable, Identifiable {
    let target_harness: String
    let source_harness: String
    let session_id: String
    let target_id: String
    let title: String
    let status: String
    let message_count: Int
    let detail: String
    let error: String?

    var id: String { "\(target_harness)-\(source_harness)-\(session_id)-\(target_id)" }
}

struct ImportResponse: Codable {
    let summary: [String: Int]
    let results: [ImportResultDTO]
}

enum SidebarSelection: Hashable {
    case allHarnesses
    case harness(String)
    case exportedFolder(URL)
}
