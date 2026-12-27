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

    var shortName: String { HarnessInfo.displayName(for: name) }

    static func iconName(for harness: String) -> String {
        switch harness {
        case "codex": return "terminal"
        case "claude": return "asterisk"
        case "antigravity": return "atom"
        case "t3": return "square.stack.3d.up"
        case "cursor": return "cursorarrow.rays"
        case "opencode": return "chevron.left.forwardslash.chevron.right"
        default: return "bubble.left.and.bubble.right"
        }
    }

    var iconName: String {
        HarnessInfo.iconName(for: name)
    }

    static func accentColor(for harness: String) -> Color {
        switch harness {
        case "codex": return SBTheme.dynamic(0x1C7F58, 0x52C795)
        case "claude": return SBTheme.dynamic(0x9C5A36, 0xDDA07A)
        case "antigravity": return SBTheme.dynamic(0x6F4DBB, 0xB39AF2)
        case "t3": return SBTheme.dynamic(0x2467B5, 0x78AEF2)
        case "cursor": return SBTheme.dynamic(0x856308, 0xDFBA52)
        case "opencode": return SBTheme.dynamic(0x51616F, 0xAAB9C6)
        default: return SBTheme.inkSecondary
        }
    }

    static func displayName(for harness: String) -> String {
        switch harness {
        case "codex": return "Codex"
        case "claude": return "Claude Code"
        case "antigravity": return "Antigravity"
        case "t3": return "T3 Code"
        case "cursor": return "Grok Build / Cursor"
        case "opencode": return "OpenCode"
        default: return harness.capitalized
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
        if cwd.isEmpty { return "No folder" }
        let url = URL(fileURLWithPath: cwd)
        return url.lastPathComponent.isEmpty ? cwd : url.lastPathComponent
    }

    var shortDate: String {
        SBFormat.relative(updated_at)
    }

    var harnessDisplayName: String { HarnessInfo.displayName(for: harness) }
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

struct DeleteResultDTO: Codable, Identifiable {
    let harness: String
    let session_id: String
    let title: String
    let status: String
    let detail: String
    let removed_paths: [String]
    let error: String?

    var id: String { "\(harness)-\(session_id)" }
}

struct DeleteResponse: Codable {
    let summary: [String: Int]
    let results: [DeleteResultDTO]
}

enum SidebarSelection: Hashable {
    case allHarnesses
    case harness(String)
    case exportedFolder(URL)
}
