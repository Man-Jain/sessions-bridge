import Foundation

enum BridgeError: LocalizedError {
    case engineNotFound
    case commandFailed(String)
    case decodeFailed(String)

    var errorDescription: String? {
        switch self {
        case .engineNotFound:
            return "Could not locate sessions_bridge.py in the app bundle or workspace."
        case .commandFailed(let msg):
            return msg
        case .decodeFailed(let msg):
            return "Invalid response from sessions_bridge: \(msg)"
        }
    }
}

final class BridgeRunner {
    static let shared = BridgeRunner()

    private init() {}

    func resolvePythonExecutable() -> String {
        if let resURL = Bundle.main.resourceURL {
            for rel in ["python/bin/python3", "python/bin/python3.14"] {
                let bundled = resURL.appendingPathComponent(rel).path
                if FileManager.default.isExecutableFile(atPath: bundled) {
                    return bundled
                }
            }
        }
        let candidates = [
            "/Library/Frameworks/Python.framework/Versions/3.15/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ]
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return path
        }
        return "/usr/bin/env"
    }

    func resolveScriptPath() throws -> (scriptURL: URL, workingDir: URL) {
        if let resURL = Bundle.main.resourceURL {
            let bundledScript = resURL.appendingPathComponent("sessions_bridge.py")
            if FileManager.default.fileExists(atPath: bundledScript.path) {
                return (bundledScript, resURL)
            }
        }
        // Fallback when running directly from repository build
        let execURL = Bundle.main.bundleURL
        var dir = execURL.deletingLastPathComponent()
        for _ in 0..<5 {
            let candidate = dir.appendingPathComponent("sessions_bridge.py")
            if FileManager.default.fileExists(atPath: candidate.path) {
                return (candidate, dir)
            }
            dir = dir.deletingLastPathComponent()
        }
        let devFallback = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Documents/Development/codex-bridge/sessions_bridge.py")
        if FileManager.default.fileExists(atPath: devFallback.path) {
            return (devFallback, devFallback.deletingLastPathComponent())
        }
        throw BridgeError.engineNotFound
    }

    func run(arguments: [String], allowExitCodes: Set<Int32> = [0]) async throws -> Data {
        let (scriptURL, workingDir) = try resolveScriptPath()
        let pythonPath = resolvePythonExecutable()

        return try await Task.detached(priority: .userInitiated) {
            let process = Process()
            if pythonPath == "/usr/bin/env" {
                process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
                process.arguments = ["python3", "-B", "-s", scriptURL.path] + arguments
            } else {
                process.executableURL = URL(fileURLWithPath: pythonPath)
                process.arguments = ["-B", "-s", scriptURL.path] + arguments
            }
            process.currentDirectoryURL = workingDir

            var env = ProcessInfo.processInfo.environment
            let extraPaths = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:\(FileManager.default.homeDirectoryForCurrentUser.path)/.local/bin:\(FileManager.default.homeDirectoryForCurrentUser.path)/.t3/bin"
            env["PATH"] = extraPaths + (env["PATH"].map { ":\($0)" } ?? "")
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONNOUSERSITE"] = "1"
            env.removeValue(forKey: "PYTHONPATH")
            env.removeValue(forKey: "PYTHONHOME")
            process.environment = env

            let stdoutPipe = Pipe()
            let stderrPipe = Pipe()
            process.standardOutput = stdoutPipe
            process.standardError = stderrPipe

            try process.run()
            let outData = stdoutPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = stderrPipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()

            if !allowExitCodes.contains(process.terminationStatus) {
                var errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                if errText.contains("Traceback (most recent call last)") {
                    // The last line of a Python traceback is the one that says what went wrong.
                    errText = errText.split(separator: "\n").last.map(String.init) ?? errText
                }
                let outText = String(data: outData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                throw BridgeError.commandFailed(errText.isEmpty ? (outText.isEmpty ? "Exited with status \(process.terminationStatus)" : outText) : errText)
            }
            return outData
        }.value
    }

    func detectHarnesses() async throws -> [HarnessInfo] {
        let data = try await run(arguments: ["harnesses", "--json"])
        do {
            return try JSONDecoder().decode([HarnessInfo].self, from: data)
        } catch {
            throw BridgeError.decodeFailed(error.localizedDescription)
        }
    }

    func listSessions(
        from selection: SidebarSelection,
        limit: Int?,
        includeTools: Bool = false,
        includeSubagents: Bool = false
    ) async throws -> [SessionSummary] {
        var args = ["list", "--json"]
        switch selection {
        case .allHarnesses:
            args += ["--from", "all"]
        case .harness(let name):
            args += ["--from", name]
        case .exportedFolder(let url):
            args += ["--from-exports", url.path]
        }
        if let limit, limit > 0 {
            args += ["--limit", String(limit)]
        }
        if includeTools { args.append("--include-tools") }
        if includeSubagents { args.append("--include-subagents") }

        let data = try await run(arguments: args)
        do {
            return try JSONDecoder().decode([SessionSummary].self, from: data)
        } catch {
            throw BridgeError.decodeFailed(error.localizedDescription)
        }
    }

    func loadSessionDetail(
        summary: SessionSummary,
        exportedFolder: URL?,
        includeTools: Bool,
        includeReasoning: Bool,
        includeDeveloper: Bool
    ) async throws -> SessionDetail? {
        var args = ["show", "--json"]
        if let folder = exportedFolder {
            args += ["--from-exports", folder.path]
        } else {
            args += ["--from", summary.harness]
        }
        args += ["--session-id", summary.session_id]
        if includeTools { args.append("--include-tools") }
        if includeReasoning { args.append("--include-reasoning") }
        if includeDeveloper { args.append("--include-developer") }

        let data = try await run(arguments: args)
        do {
            let items = try JSONDecoder().decode([SessionDetail].self, from: data)
            return items.first
        } catch {
            throw BridgeError.decodeFailed(error.localizedDescription)
        }
    }

    func exportSessions(
        selection: SidebarSelection,
        sessionIds: [String],
        outputDir: URL,
        format: String,
        includeTools: Bool,
        includeReasoning: Bool,
        includeDeveloper: Bool
    ) async throws -> ExportResponse {
        var args = ["export", "--json", "-o", outputDir.path, "-f", format]
        switch selection {
        case .allHarnesses:
            args += ["--from", "all"]
        case .harness(let name):
            args += ["--from", name]
        case .exportedFolder(let url):
            args += ["--from-exports", url.path]
        }
        for sid in sessionIds {
            args += ["--session-id", sid]
        }
        if includeTools { args.append("--include-tools") }
        if includeReasoning { args.append("--include-reasoning") }
        if includeDeveloper { args.append("--include-developer") }

        let data = try await run(arguments: args)
        do {
            return try JSONDecoder().decode(ExportResponse.self, from: data)
        } catch {
            throw BridgeError.decodeFailed(error.localizedDescription)
        }
    }

    func importSessions(
        selection: SidebarSelection,
        sessionIds: [String],
        toHarness: String,
        dryRun: Bool,
        overwrite: Bool,
        maxMessages: Int,
        includeTools: Bool,
        includeReasoning: Bool,
        agyMode: String,
        model: String?,
        t3Provider: String?,
        targetPath: String?
    ) async throws -> ImportResponse {
        var args = ["import", "--json", "--to", toHarness, "--max-messages", String(maxMessages)]
        switch selection {
        case .allHarnesses:
            args += ["--from", "all"]
        case .harness(let name):
            args += ["--from", name]
        case .exportedFolder(let url):
            args += ["--from-exports", url.path]
        }
        for sid in sessionIds {
            args += ["--session-id", sid]
        }
        if dryRun { args.append("--dry-run") }
        if overwrite { args.append("--overwrite") }
        if includeTools { args.append("--include-tools") }
        if includeReasoning { args.append("--include-reasoning") }
        if toHarness == "antigravity" {
            args += ["--mode", agyMode]
        }
        if let t3Provider, toHarness == "t3", !t3Provider.isEmpty {
            args += ["--t3-provider", t3Provider]
        }
        if let model, !model.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            args += ["--model", model.trimmingCharacters(in: .whitespacesAndNewlines)]
        }
        if let targetPath, !targetPath.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            args += ["--target", targetPath]
        }

        let data = try await run(arguments: args)
        do {
            return try JSONDecoder().decode(ImportResponse.self, from: data)
        } catch {
            throw BridgeError.decodeFailed(error.localizedDescription)
        }
    }

    func deleteSessions(
        harnesses: [String],
        sessionIds: [String],
        dryRun: Bool,
        permanent: Bool
    ) async throws -> DeleteResponse {
        var args = ["delete", "--json", "--from", harnesses.joined(separator: ",")]
        for sid in sessionIds {
            args += ["--session-id", sid]
        }
        if dryRun {
            args.append("--dry-run")
        } else {
            args.append("--yes")
        }
        if permanent {
            args.append("--permanent")
        }

        let data = try await run(arguments: args, allowExitCodes: [0, 1])
        do {
            return try JSONDecoder().decode(DeleteResponse.self, from: data)
        } catch {
            throw BridgeError.decodeFailed(error.localizedDescription)
        }
    }
}
