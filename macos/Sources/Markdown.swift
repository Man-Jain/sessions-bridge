import SwiftUI

enum MarkdownBlock {
    case heading(level: Int, AttributedString)
    case paragraph(AttributedString)
    case item(marker: String?, depth: Int, AttributedString)
    case quote(AttributedString)
    case table(header: [AttributedString], rows: [[AttributedString]])
    case code(language: String, content: String)
    case rule
}

/// Parses once per distinct message; rows are rebuilt often while scrolling.
enum MarkdownParser {
    private final class Box { let blocks: [MarkdownBlock]; init(_ b: [MarkdownBlock]) { blocks = b } }
    private static let cache: NSCache<NSString, Box> = {
        let c = NSCache<NSString, Box>()
        c.countLimit = 400
        return c
    }()

    static func blocks(_ source: String) -> [MarkdownBlock] {
        if let hit = cache.object(forKey: source as NSString) { return hit.blocks }
        let parsed = parse(source)
        cache.setObject(Box(parsed), forKey: source as NSString)
        return parsed
    }

    static func inline(_ source: String) -> AttributedString {
        let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        guard var text = try? AttributedString(markdown: source, options: options) else { return AttributedString(source) }
        let codeRuns = text.runs.filter { $0.inlinePresentationIntent?.contains(.code) == true }.map(\.range)
        for range in codeRuns {
            text[range].font = .system(size: 12.5, design: .monospaced)
            text[range].backgroundColor = SBTheme.wash
        }
        let links = text.runs.filter { $0.link != nil }.map(\.range)
        for range in links { text[range].foregroundColor = SBTheme.link }
        return text
    }

    private static func cells(_ line: String) -> [String] {
        var row = line.trimmingCharacters(in: .whitespaces)
        if row.hasPrefix("|") { row.removeFirst() }
        if row.hasSuffix("|") { row.removeLast() }
        return row.components(separatedBy: "|").map { $0.trimmingCharacters(in: .whitespaces) }
    }

    private static func isDivider(_ line: String) -> Bool {
        let t = line.trimmingCharacters(in: .whitespaces)
        return t.contains("-") && t.contains("|") && t.allSatisfy { "|-: ".contains($0) }
    }

    private static func parse(_ source: String) -> [MarkdownBlock] {
        var blocks: [MarkdownBlock] = []
        var paragraph: [String] = []
        let lines = source.components(separatedBy: .newlines)

        func flush() {
            guard let first = paragraph.first else { return }
            let text = inline(paragraph.map { $0.trimmingCharacters(in: .whitespaces) }.joined(separator: "\n"))
            let indent = first.prefix { $0 == " " }.count
            if indent >= 2, case .item = blocks.last {
                // An indented paragraph belongs to the list item above it.
                blocks.append(.item(marker: "", depth: min(4, max(0, indent / 2 - 1)), text))
            } else {
                blocks.append(.paragraph(text))
            }
            paragraph.removeAll()
        }

        var i = 0
        while i < lines.count {
            let line = lines[i]
            let t = line.trimmingCharacters(in: .whitespaces)
            i += 1
            if t.hasPrefix("```") {
                flush()
                var code: [String] = []
                while i < lines.count, !lines[i].trimmingCharacters(in: .whitespaces).hasPrefix("```") {
                    code.append(lines[i])
                    i += 1
                }
                i += 1
                blocks.append(.code(language: String(t.dropFirst(3)).trimmingCharacters(in: .whitespaces), content: code.joined(separator: "\n")))
            } else if t.isEmpty {
                flush()
            } else if t == "---" || t == "***" || t == "___" {
                flush()
                blocks.append(.rule)
            } else if t.hasPrefix("#"), let space = t.firstIndex(of: " "),
                      t[..<space].allSatisfy({ $0 == "#" }), t.distance(from: t.startIndex, to: space) <= 6 {
                flush()
                blocks.append(.heading(level: t.distance(from: t.startIndex, to: space), inline(String(t[space...].dropFirst()))))
            } else if t.hasPrefix(">") {
                flush()
                var quote = [String(t.dropFirst()).trimmingCharacters(in: .whitespaces)]
                while i < lines.count, lines[i].trimmingCharacters(in: .whitespaces).hasPrefix(">") {
                    quote.append(String(lines[i].trimmingCharacters(in: .whitespaces).dropFirst()).trimmingCharacters(in: .whitespaces))
                    i += 1
                }
                blocks.append(.quote(inline(quote.joined(separator: "\n"))))
            } else if t.contains("|"), i < lines.count, isDivider(lines[i]) {
                flush()
                let header = cells(t)
                i += 1
                var rows: [[AttributedString]] = []
                while i < lines.count, lines[i].contains("|") {
                    // Every row gets exactly as many cells as the header.
                    var row = cells(lines[i]).prefix(header.count).map(inline)
                    while row.count < header.count { row.append(AttributedString("")) }
                    rows.append(row)
                    i += 1
                }
                blocks.append(.table(header: header.map(inline), rows: rows))
            } else if let item = listItem(line, t) {
                flush()
                blocks.append(item)
            } else {
                paragraph.append(line)
            }
        }
        flush()
        return blocks
    }

    private static func listItem(_ line: String, _ t: String) -> MarkdownBlock? {
        let depth = min(4, line.prefix { $0 == " " || $0 == "\t" }.reduce(0) { $0 + ($1 == "\t" ? 4 : 1) } / 2)
        if t.hasPrefix("- ") || t.hasPrefix("* ") || t.hasPrefix("+ ") {
            return .item(marker: nil, depth: depth, inline(String(t.dropFirst(2))))
        }
        let digits = t.prefix { $0.isASCII && $0.isNumber }
        let rest = t.dropFirst(digits.count)
        if !digits.isEmpty, digits.count <= 3, rest.hasPrefix(". ") || rest.hasPrefix(") ") {
            return .item(marker: "\(digits).", depth: depth, inline(String(rest.dropFirst(2))))
        }
        return nil
    }
}

struct MarkdownView: View {
    let source: String

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(Array(MarkdownParser.blocks(source).enumerated()), id: \.offset) { _, block in
                view(for: block)
            }
        }
        .foregroundStyle(SBTheme.ink)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private func view(for block: MarkdownBlock) -> some View {
        switch block {
        case .heading(let level, let text):
            Text(text)
                .font(.system(size: level == 1 ? 19 : (level == 2 ? 16.5 : 14), weight: .semibold))
                .padding(.top, level <= 2 ? 8 : 4)
                .textSelection(.enabled)
                .accessibilityAddTraits(.isHeader)
        case .paragraph(let text):
            prose(text)
        case .item(let marker, let depth, let text):
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(marker ?? "•")
                    .font(SBFont.body.monospacedDigit())
                    .foregroundStyle(SBTheme.inkTertiary)
                    .frame(minWidth: 14, alignment: .trailing)
                prose(text)
            }
            .padding(.leading, CGFloat(depth) * 18)
            .padding(.vertical, -2)
        case .quote(let text):
            prose(text)
                .foregroundStyle(SBTheme.inkSecondary)
                .padding(.leading, 14)
                .overlay(alignment: .leading) {
                    Rectangle().fill(SBTheme.washStrong).frame(width: 2)
                }
        case .table(let header, let rows):
            MarkdownTable(header: header, rows: rows)
        case .code(let language, let content):
            CodeBlock(language: language, code: content)
        case .rule:
            Rectangle().fill(SBTheme.hairline).frame(height: 1).padding(.vertical, 6)
        }
    }

    private func prose(_ text: AttributedString) -> some View {
        Text(text)
            .font(SBFont.body)
            .lineSpacing(4)
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)
    }
}

private struct MarkdownTable: View {
    let header: [AttributedString]
    let rows: [[AttributedString]]

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            Grid(alignment: .topLeading, horizontalSpacing: 20, verticalSpacing: 8) {
                GridRow {
                    ForEach(header.indices, id: \.self) { i in
                        cell(header[i]).fontWeight(.semibold)
                    }
                }
                ForEach(rows.indices, id: \.self) { r in
                    Rectangle().fill(SBTheme.hairline).frame(height: 1).gridCellUnsizedAxes(.horizontal)
                    GridRow {
                        ForEach(rows[r].indices, id: \.self) { c in cell(rows[r][c]) }
                    }
                }
            }
            .padding(.vertical, 4)
        }
    }

    private func cell(_ text: AttributedString) -> some View {
        Text(text)
            .font(SBFont.label)
            .textSelection(.enabled)
            .frame(maxWidth: 260, alignment: .leading)
            .fixedSize(horizontal: false, vertical: true)
    }
}

struct CodeBlock: View {
    let language: String
    let code: String
    /// What Copy puts on the clipboard, when `code` is only an excerpt of it.
    var fullText: String?

    @Local private var expanded = false
    private static let collapsedLines = 24

    var body: some View {
        let lines = code.components(separatedBy: "\n")
        let isLong = lines.count > Self.collapsedLines + 6
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(language.isEmpty ? "Code" : language)
                    .font(SBFont.small)
                    .foregroundStyle(SBTheme.inkTertiary)
                Spacer()
                CopyButton(text: fullText ?? code, label: "Copy")
            }
            .padding(.leading, 14)
            .padding(.trailing, 6)
            .padding(.top, 4)
            ScrollView(.horizontal, showsIndicators: false) {
                Text(isLong && !expanded ? lines.prefix(Self.collapsedLines).joined(separator: "\n") : code)
                    .font(SBFont.mono)
                    .lineSpacing(3)
                    .foregroundStyle(SBTheme.ink)
                    .textSelection(.enabled)
                    .padding(.horizontal, 14)
                    .padding(.bottom, 12)
            }
            if isLong {
                Button(expanded ? "Show less" : "Show all \(lines.count) lines") {
                    withAnimation(SBMotion.swap) { expanded.toggle() }
                }
                .buttonStyle(SBButtonStyle(kind: .quiet))
                .padding(.leading, 4)
                .padding(.bottom, 6)
            }
        }
        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(SBTheme.code))
    }
}
