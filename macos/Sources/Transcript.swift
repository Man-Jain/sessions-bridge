import Foundation

/// One tool call with its output, or one piece of reasoning.
struct TranscriptStep: Identifiable {
    let id: Int
    let name: String
    let callID: String
    var input: String
    var output: String
    let isReasoning: Bool

    /// Tool arguments as a dictionary, when they were stored as a JSON object.
    private var arguments: [String: Any]? {
        guard input.hasPrefix("{"), input.utf8.count < 200_000 else { return nil }
        return (try? JSONSerialization.jsonObject(with: Data(input.utf8))) as? [String: Any]
    }

    /// Arguments laid out as "name: value" with real line breaks instead of escaped JSON.
    var readableInput: String {
        guard let arguments, !arguments.isEmpty else { return input }
        return arguments.keys.sorted().map { key in
            let value = arguments[key] as? String ?? Self.compact(arguments[key])
            return value.contains("\n") ? "\(key):\n\(value)" : "\(key): \(value)"
        }.joined(separator: "\n")
    }

    private static func compact(_ value: Any?) -> String {
        guard let value,
              let data = try? JSONSerialization.data(withJSONObject: value, options: [.fragmentsAllowed, .withoutEscapingSlashes])
        else { return "" }
        return String(decoding: data, as: UTF8.self)
    }

    var preview: String {
        var source = input.isEmpty ? output : input
        if let arguments {
            // The one argument that says what the call did.
            let telling = ["command", "cmd", "file_path", "path", "pattern", "query", "url", "description"]
            if let value = telling.lazy.compactMap({ arguments[$0] as? String }).first(where: { !$0.isEmpty }) { source = value }
        }
        let flat = source.prefix(400).split(whereSeparator: \.isWhitespace).joined(separator: " ")
        return String(flat.prefix(160))
    }
}

struct TranscriptItem: Identifiable {
    enum Kind {
        case prompt(ChatMessageDTO)
        case speaker(model: String?, timestamp: String)
        case reply(ChatMessageDTO)
        case steps([TranscriptStep])
        case notice(ChatMessageDTO)
    }

    let id: Int
    let kind: Kind
}

/// A user prompt, used as a jump target in long sessions.
struct Waypoint: Identifiable {
    let id: Int
    let preview: String
}

/// Agents write one record per tool call, so a single answer can span dozens of
/// messages. This folds each run of work into one item between prompts and replies.
struct Transcript {
    let items: [TranscriptItem]
    let waypoints: [Waypoint]

    static let empty = Transcript(items: [], waypoints: [])

    private init(items: [TranscriptItem], waypoints: [Waypoint]) {
        self.items = items
        self.waypoints = waypoints
    }

    init(detail: SessionDetail, showTools: Bool, showReasoning: Bool) {
        var items: [TranscriptItem] = []
        var waypoints: [Waypoint] = []
        var steps: [TranscriptStep] = []
        var stepsID = 0
        var stepCounter = 0
        var speakerShown = false
        var lastModel: String?

        func flushSteps() {
            guard !steps.isEmpty else { return }
            items.append(TranscriptItem(id: stepsID, kind: .steps(steps)))
            steps.removeAll()
        }

        func addStep(_ step: TranscriptStep, slot: Int) {
            if steps.isEmpty { stepsID = slot + 1 }
            steps.append(step)
        }

        // Ids derive from the message index, so toggling tools keeps the scroll position.
        for (index, msg) in detail.messages.enumerated() {
            let slot = index * 4
            let trimmed = msg.text.trimmingCharacters(in: .whitespacesAndNewlines)
            // The engine writes this placeholder on records that only carry tool output.
            let hasText = !trimmed.isEmpty && trimmed != "(tool results)"

            if msg.role == "user" {
                flushSteps()
                guard hasText else { continue }
                items.append(TranscriptItem(id: slot, kind: .prompt(msg)))
                waypoints.append(Waypoint(id: slot, preview: Self.firstLine(msg.text)))
                speakerShown = false
                continue
            }
            if msg.role == "system" || msg.role == "developer" {
                flushSteps()
                if hasText { items.append(TranscriptItem(id: slot, kind: .notice(msg))) }
                continue
            }

            var incoming: [TranscriptStep] = []
            for text in msg.reasoning ?? [] where showReasoning {
                stepCounter += 1
                incoming.append(TranscriptStep(id: stepCounter, name: "Reasoning", callID: "", input: text, output: "", isReasoning: true))
            }
            for tool in msg.tools ?? [] {
                // T3 stores reasoning as a tool event.
                let isReasoning = tool.name == "reasoning"
                guard isReasoning ? showReasoning : showTools else { continue }
                if tool.kind == "output" {
                    // Pair by call id. Without one, only trust the step directly before it.
                    if !tool.call_id.isEmpty {
                        if let i = incoming.lastIndex(where: { $0.callID == tool.call_id }) {
                            incoming[i].output = tool.content
                            continue
                        }
                        if let i = steps.lastIndex(where: { $0.callID == tool.call_id }) {
                            steps[i].output = tool.content
                            continue
                        }
                    } else if let last = incoming.last, last.output.isEmpty, !last.isReasoning, !last.input.isEmpty {
                        incoming[incoming.count - 1].output = tool.content
                        continue
                    }
                }
                stepCounter += 1
                let isOutput = tool.kind == "output"
                incoming.append(TranscriptStep(
                    id: stepCounter,
                    name: isReasoning ? "Reasoning" : tool.name,
                    callID: tool.call_id,
                    input: isOutput ? "" : tool.content,
                    output: isOutput ? tool.content : "",
                    isReasoning: isReasoning
                ))
            }

            guard hasText || !incoming.isEmpty else { continue }
            if !speakerShown || (msg.model != nil && msg.model != lastModel) {
                flushSteps()
                let model = msg.model ?? detail.model
                items.append(TranscriptItem(id: slot, kind: .speaker(model: model, timestamp: msg.timestamp)))
                speakerShown = true
                lastModel = msg.model ?? lastModel
            }
            for step in incoming { addStep(step, slot: slot) }
            if hasText {
                flushSteps()
                items.append(TranscriptItem(id: slot + 2, kind: .reply(msg)))
            }
        }
        flushSteps()
        self.init(items: items, waypoints: waypoints)
    }

    private static func firstLine(_ text: String) -> String {
        let flat = text.prefix(1200).split(whereSeparator: \.isWhitespace).joined(separator: " ")
        // Drop Markdown syntax: a link should preview as its label, not its address.
        let plain = (try? AttributedString(markdown: flat)).map { String($0.characters) } ?? flat
        return String(plain.prefix(180))
    }
}
