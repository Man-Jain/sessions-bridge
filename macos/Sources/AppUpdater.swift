import AppKit
import CryptoKit
import Foundation
import SwiftUI

struct GitHubAsset: Codable, Hashable {
    let name: String
    let browser_download_url: String
    let size: Int
    let content_type: String?
    let digest: String?
    let updated_at: String?
}

struct GitHubRelease: Codable {
    let tag_name: String
    let name: String?
    let body: String?
    let html_url: String
    let draft: Bool?
    let prerelease: Bool?
    let published_at: String?
    let assets: [GitHubAsset]
}

struct SemVer: Comparable, Hashable {
    let major: Int
    let minor: Int
    let patch: Int
    let prerelease: String

    init?(_ raw: String) {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.hasPrefix("v") || s.hasPrefix("V") {
            s.removeFirst()
        }
        guard !s.isEmpty else { return nil }
        let partsPlus = s.split(separator: "+", maxSplits: 1)
        let mainAndPre = String(partsPlus[0]).split(separator: "-", maxSplits: 1)
        let nums = mainAndPre[0].split(separator: ".").compactMap { Int($0) }
        guard !nums.isEmpty else { return nil }
        self.major = nums[0]
        self.minor = nums.count > 1 ? nums[1] : 0
        self.patch = nums.count > 2 ? nums[2] : 0
        self.prerelease = mainAndPre.count > 1 ? String(mainAndPre[1]) : ""
    }

    static func < (lhs: SemVer, rhs: SemVer) -> Bool {
        if lhs.major != rhs.major { return lhs.major < rhs.major }
        if lhs.minor != rhs.minor { return lhs.minor < rhs.minor }
        if lhs.patch != rhs.patch { return lhs.patch < rhs.patch }
        if lhs.prerelease.isEmpty != rhs.prerelease.isEmpty {
            // Stable release (empty prerelease) is newer than a prerelease of same numbers.
            return !lhs.prerelease.isEmpty
        }
        return lhs.prerelease.localizedStandardCompare(rhs.prerelease) == .orderedAscending
    }

    var stringValue: String {
        let base = "\(major).\(minor).\(patch)"
        return prerelease.isEmpty ? base : "\(base)-\(prerelease)"
    }
}

struct UpdateReleaseInfo {
    let release: GitHubRelease
    let asset: GitHubAsset?
    let remoteVersion: SemVer?
    let remoteBuild: Int?

    var displayVersion: String {
        if let v = remoteVersion { return "v\(v.stringValue)" }
        let raw = release.tag_name.trimmingCharacters(in: .whitespacesAndNewlines)
        return raw.hasPrefix("v") ? raw : "v\(raw)"
    }
}

enum UpdatePhase: Equatable {
    case idle
    case checking
    case upToDate
    case available
    case downloading(progress: Double, received: Int64, total: Int64)
    case verifying
    case staging
    case installing
    case failed(String)

    var isBusy: Bool {
        switch self {
        case .checking, .downloading, .verifying, .staging, .installing:
            return true
        case .idle, .upToDate, .available, .failed:
            return false
        }
    }
}

enum AppUpdateError: LocalizedError {
    case badResponse(String)
    case noReleaseFound
    case noAssetFound
    case downloadFailed(String)
    case checksumMismatch
    case mountFailed(String)
    case appNotFoundInArchive
    case invalidBundle(String)
    case installFailed(String)

    var errorDescription: String? {
        switch self {
        case .badResponse(let msg): return msg
        case .noReleaseFound: return "No published GitHub releases were found yet."
        case .noAssetFound: return "This release does not include a macOS .dmg or .zip asset."
        case .downloadFailed(let msg): return "Download failed: \(msg)"
        case .checksumMismatch: return "Downloaded update failed SHA-256 verification."
        case .mountFailed(let msg): return "Could not open downloaded update: \(msg)"
        case .appNotFoundInArchive: return "SessionsBridge.app was not found inside the downloaded archive."
        case .invalidBundle(let msg): return "Downloaded app bundle failed verification: \(msg)"
        case .installFailed(let msg): return "Could not replace the installed app: \(msg)"
        }
    }
}

private final class DownloadProgressDelegate: NSObject, URLSessionDownloadDelegate {
    var onProgress: ((Int64, Int64) -> Void)?
    var onComplete: ((Result<URL, Error>) -> Void)?
    private var finished = false

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didWriteData bytesWritten: Int64,
        totalBytesWritten: Int64,
        totalBytesExpectedToWrite: Int64
    ) {
        onProgress?(totalBytesWritten, totalBytesExpectedToWrite)
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didFinishDownloadingTo location: URL
    ) {
        guard !finished else { return }
        finished = true
        if let http = downloadTask.response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
            onComplete?(.failure(AppUpdateError.downloadFailed("HTTP \(http.statusCode)")))
            return
        }
        let tempCopy = FileManager.default.temporaryDirectory
            .appendingPathComponent("sb-dl-\(UUID().uuidString)-\(downloadTask.originalRequest?.url?.lastPathComponent ?? "update.dmg")")
        do {
            try? FileManager.default.removeItem(at: tempCopy)
            try FileManager.default.moveItem(at: location, to: tempCopy)
            onComplete?(.success(tempCopy))
        } catch {
            onComplete?(.failure(error))
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard !finished, let error else { return }
        finished = true
        onComplete?(.failure(error))
    }
}

@MainActor
final class AppUpdater: ObservableObject {
    static let shared = AppUpdater()

    static let autoCheckKey = "autoCheckUpdates"
    private static let lastCheckKey = "lastUpdateCheckEpoch"
    private static let autoCheckInterval: TimeInterval = 6 * 3600

    @Published private(set) var phase: UpdatePhase = .idle
    @Published private(set) var latestInfo: UpdateReleaseInfo?
    @Published private(set) var lastCheckedAt: Date?

    private var downloadSession: URLSession?
    private var downloadTask: URLSessionDownloadTask?
    private var activeWorkDir: URL?

    let githubRepo: String
    let currentVersionString: String
    let currentBuildNumber: Int

    private init() {
        let info = Bundle.main.infoDictionary ?? [:]
        self.githubRepo = (info["SBGitHubRepo"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            .nonEmpty ?? "Man-Jain/sessions-bridge"
        self.currentVersionString = (info["CFBundleShortVersionString"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .nonEmpty ?? "0.2.0"
        if let buildStr = info["CFBundleVersion"] as? String, let n = Int(buildStr.trimmingCharacters(in: .whitespacesAndNewlines)) {
            self.currentBuildNumber = n
        } else {
            self.currentBuildNumber = 1
        }
        let saved = UserDefaults.standard.double(forKey: Self.lastCheckKey)
        if saved > 0 {
            self.lastCheckedAt = Date(timeIntervalSince1970: saved)
        }
    }

    var currentSemVer: SemVer? { SemVer(currentVersionString) }

    var hasUpdateAvailable: Bool {
        guard let info = latestInfo else { return false }
        return Self.isNewer(remote: info, thanVersion: currentSemVer, build: currentBuildNumber)
    }

    var releasesPageURL: URL {
        if let html = latestInfo?.release.html_url, let u = URL(string: html) {
            return u
        }
        return URL(string: "https://github.com/\(githubRepo)/releases/latest")!
    }

    static func isNewer(remote: UpdateReleaseInfo, thanVersion localVer: SemVer?, build localBuild: Int) -> Bool {
        if let rVer = remote.remoteVersion, let lVer = localVer {
            if rVer != lVer {
                return rVer > lVer
            }
            if let rBuild = remote.remoteBuild {
                return rBuild > localBuild
            }
            return false
        }
        if let rBuild = remote.remoteBuild {
            return rBuild > localBuild
        }
        return remote.release.tag_name.trimmingCharacters(in: .whitespacesAndNewlines) != ""
    }

    func checkOnLaunchIfNeeded() async {
        let enabled: Bool
        if UserDefaults.standard.object(forKey: Self.autoCheckKey) == nil {
            enabled = true
        } else {
            enabled = UserDefaults.standard.bool(forKey: Self.autoCheckKey)
        }
        guard enabled else { return }

        let last = UserDefaults.standard.double(forKey: Self.lastCheckKey)
        if last > 0 && Date().timeIntervalSince1970 - last < Self.autoCheckInterval {
            return
        }
        try? await Task.sleep(nanoseconds: 1_500_000_000)
        await checkForUpdates(silent: true)
    }

    func checkForUpdates(silent: Bool = false) async {
        if phase.isBusy { return }
        if !silent {
            phase = .checking
        }

        do {
            let release = try await fetchLatestRelease()
            let asset = selectAsset(from: release.assets)
            let remoteVer = SemVer(release.tag_name)
            let remoteBuild = Self.parseBuildNumber(from: release)
            let info = UpdateReleaseInfo(
                release: release,
                asset: asset,
                remoteVersion: remoteVer,
                remoteBuild: remoteBuild
            )
            latestInfo = info
            let now = Date()
            lastCheckedAt = now
            UserDefaults.standard.set(now.timeIntervalSince1970, forKey: Self.lastCheckKey)

            if Self.isNewer(remote: info, thanVersion: currentSemVer, build: currentBuildNumber) {
                phase = .available
            } else if !silent || phase != .available {
                phase = .upToDate
            }
        } catch {
            if silent {
                if case .checking = phase {
                    phase = .idle
                }
            } else {
                phase = .failed(error.localizedDescription)
            }
        }
    }

    func cancelActiveUpdate() {
        downloadTask?.cancel()
        downloadSession?.invalidateAndCancel()
        downloadTask = nil
        downloadSession = nil
        if let dir = activeWorkDir {
            try? FileManager.default.removeItem(at: dir)
            activeWorkDir = nil
        }
        phase = hasUpdateAvailable ? .available : .upToDate
    }

    func downloadAndInstall(info: UpdateReleaseInfo) async {
        guard !phase.isBusy else { return }
        guard let asset = info.asset ?? selectAsset(from: info.release.assets),
              let url = URL(string: asset.browser_download_url) else {
            phase = .failed(AppUpdateError.noAssetFound.localizedDescription)
            return
        }

        let workDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("sessions-bridge-update-\(UUID().uuidString)", isDirectory: true)
        activeWorkDir = workDir

        do {
            try FileManager.default.createDirectory(at: workDir, withIntermediateDirectories: true)

            let expectedTotal = Int64(asset.size)
            phase = .downloading(progress: 0, received: 0, total: expectedTotal)

            let downloadedFile = try await downloadAsset(from: url, expectedBytes: expectedTotal)

            phase = .verifying
            if let expectedDigest = Self.parseSHA256Digest(asset.digest) {
                let actualDigest = try await Task.detached(priority: .userInitiated) {
                    try Self.sha256Hex(of: downloadedFile)
                }.value
                guard actualDigest.caseInsensitiveCompare(expectedDigest) == .orderedSame else {
                    throw AppUpdateError.checksumMismatch
                }
            }

            phase = .staging
            let stagedApp = try await Task.detached(priority: .userInitiated) {
                try Self.stageApp(from: downloadedFile, in: workDir, assetName: asset.name)
            }.value
            try? FileManager.default.removeItem(at: downloadedFile)

            phase = .verifying
            try await Task.detached(priority: .userInitiated) {
                try Self.verifyStagedApp(at: stagedApp, expectedBundleID: Bundle.main.bundleIdentifier)
            }.value

            phase = .installing
            let targetApp = Self.resolveInstallDestination()
            try Self.launchInstallerAndTerminate(stagedApp: stagedApp, targetApp: targetApp, workDir: workDir)
        } catch is CancellationError {
            try? FileManager.default.removeItem(at: workDir)
            activeWorkDir = nil
            phase = hasUpdateAvailable ? .available : .upToDate
        } catch let urlErr as NSError where urlErr.domain == NSURLErrorDomain && urlErr.code == NSURLErrorCancelled {
            try? FileManager.default.removeItem(at: workDir)
            activeWorkDir = nil
            phase = hasUpdateAvailable ? .available : .upToDate
        } catch {
            try? FileManager.default.removeItem(at: workDir)
            activeWorkDir = nil
            phase = .failed(error.localizedDescription)
        }
    }

    // MARK: - GitHub API & Asset Selection

    private func fetchLatestRelease() async throws -> GitHubRelease {
        let latestURL = URL(string: "https://api.github.com/repos/\(githubRepo)/releases/latest")!
        var req = URLRequest(url: latestURL)
        req.timeoutInterval = 15
        req.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        req.setValue("SessionsBridge/\(currentVersionString)", forHTTPHeaderField: "User-Agent")

        let (data, resp) = try await URLSession.shared.data(for: req)
        if let http = resp as? HTTPURLResponse {
            if http.statusCode == 200 {
                return try JSONDecoder().decode(GitHubRelease.self, from: data)
            }
            if http.statusCode != 404 {
                throw AppUpdateError.badResponse(Self.formatGitHubHTTPError(status: http.statusCode, data: data))
            }
        }

        // Fallback: list releases and pick first non-draft release
        let listURL = URL(string: "https://api.github.com/repos/\(githubRepo)/releases?per_page=10")!
        var listReq = URLRequest(url: listURL)
        listReq.timeoutInterval = 15
        listReq.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        listReq.setValue("SessionsBridge/\(currentVersionString)", forHTTPHeaderField: "User-Agent")
        let (listData, listResp) = try await URLSession.shared.data(for: listReq)
        if let http = listResp as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
            throw AppUpdateError.badResponse(Self.formatGitHubHTTPError(status: http.statusCode, data: listData))
        }
        let releases = try JSONDecoder().decode([GitHubRelease].self, from: listData)
        guard let picked = releases.first(where: { !($0.draft ?? false) && !($0.prerelease ?? false) })
            ?? releases.first(where: { !($0.draft ?? false) }) else {
            throw AppUpdateError.noReleaseFound
        }
        return picked
    }

    private static func formatGitHubHTTPError(status: Int, data: Data) -> String {
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let msg = obj["message"] as? String {
            return "GitHub returned HTTP \(status): \(msg)"
        }
        return "GitHub returned HTTP \(status)."
    }

    private func selectAsset(from assets: [GitHubAsset]) -> GitHubAsset? {
        #if arch(arm64)
        let preferredTokens = ["arm64", "aarch64", "universal"]
        let rejectedTokens = ["x86_64", "x64", "intel", "amd64"]
        #else
        let preferredTokens = ["x86_64", "x64", "intel", "universal"]
        let rejectedTokens = ["arm64", "aarch64"]
        #endif

        func score(_ asset: GitHubAsset) -> Int {
            let lower = asset.name.lowercased()
            let isDMG = lower.hasSuffix(".dmg")
            let isZIP = lower.hasSuffix(".zip")
            guard isDMG || isZIP else { return -1 }

            var pts = isDMG ? 100 : 50
            if lower.contains("sessionsbridge") || lower.contains("sessions-bridge") {
                pts += 20
            }
            if preferredTokens.contains(where: { lower.contains($0) }) {
                pts += 30
            }
            if rejectedTokens.contains(where: { lower.contains($0) }) {
                pts -= 40
            }
            return pts
        }

        return assets
            .map { ($0, score($0)) }
            .filter { $0.1 > 0 }
            .sorted { $0.1 > $1.1 }
            .first?.0
    }

    private static func parseBuildNumber(from release: GitHubRelease) -> Int? {
        let haystack = "\(release.tag_name)\n\(release.name ?? "")\n\(release.body ?? "")"
        let pattern = #"(?:build[:\s#-]+)(\d+)"#
        guard let regex = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]) else {
            return nil
        }
        let range = NSRange(haystack.startIndex..<haystack.endIndex, in: haystack)
        guard let match = regex.firstMatch(in: haystack, range: range),
              match.numberOfRanges > 1,
              let numRange = Range(match.range(at: 1), in: haystack) else {
            return nil
        }
        return Int(haystack[numRange])
    }

    private static func parseSHA256Digest(_ raw: String?) -> String? {
        guard let raw = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return nil
        }
        if raw.lowercased().hasPrefix("sha256:") {
            let hex = String(raw.dropFirst("sha256:".count)).trimmingCharacters(in: .whitespacesAndNewlines)
            return hex.count == 64 ? hex : nil
        }
        return raw.count == 64 ? raw : nil
    }

    // MARK: - Download

    private func downloadAsset(from url: URL, expectedBytes: Int64) async throws -> URL {
        try await withCheckedThrowingContinuation { continuation in
            let delegate = DownloadProgressDelegate()
            delegate.onProgress = { [weak self] written, totalExpected in
                let total = totalExpected > 0 ? totalExpected : expectedBytes
                let fraction = total > 0 ? min(1.0, max(0.0, Double(written) / Double(total))) : 0
                Task { @MainActor [weak self] in
                    self?.phase = .downloading(progress: fraction, received: written, total: total)
                }
            }
            delegate.onComplete = { [weak self] result in
                Task { @MainActor [weak self] in
                    self?.downloadTask = nil
                    self?.downloadSession?.finishTasksAndInvalidate()
                    self?.downloadSession = nil
                    continuation.resume(with: result)
                }
            }

            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForResource = 600
            let session = URLSession(configuration: config, delegate: delegate, delegateQueue: nil)
            var req = URLRequest(url: url)
            req.setValue("SessionsBridge/\(currentVersionString)", forHTTPHeaderField: "User-Agent")
            let task = session.downloadTask(with: req)
            self.downloadSession = session
            self.downloadTask = task
            task.resume()
        }
    }

    // MARK: - Verification, Extraction, Replacement

    nonisolated private static func sha256Hex(of fileURL: URL) throws -> String {
        let handle = try FileHandle(forReadingFrom: fileURL)
        defer { try? handle.close() }
        var hasher = SHA256()
        while true {
            let chunk = try handle.read(upToCount: 1024 * 1024) ?? Data()
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
        }
        let digest = hasher.finalize()
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    nonisolated private static func runTool(_ executable: String, _ args: [String]) throws -> (Int32, String) {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = args
        proc.standardInput = FileHandle.nullDevice
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        try proc.run()
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        let text = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return (proc.terminationStatus, text)
    }

    nonisolated private static func stageApp(from archiveURL: URL, in workDir: URL, assetName: String) throws -> URL {
        let lower = assetName.lowercased()
        let stagedApp = workDir.appendingPathComponent("SessionsBridge.app", isDirectory: true)
        try? FileManager.default.removeItem(at: stagedApp)

        if lower.hasSuffix(".dmg") {
            let mountPoint = workDir.appendingPathComponent("mnt", isDirectory: true)
            try FileManager.default.createDirectory(at: mountPoint, withIntermediateDirectories: true)
            let (attachCode, attachOut) = try runTool(
                "/usr/bin/hdiutil",
                ["attach", archiveURL.path, "-nobrowse", "-readonly", "-mountpoint", mountPoint.path]
            )
            guard attachCode == 0 else {
                throw AppUpdateError.mountFailed(attachOut)
            }
            defer {
                _ = try? runTool("/usr/bin/hdiutil", ["detach", mountPoint.path, "-force"])
            }

            let foundApp = try findAppBundle(inside: mountPoint)
            let (copyCode, copyOut) = try runTool("/usr/bin/ditto", [foundApp.path, stagedApp.path])
            guard copyCode == 0 else {
                throw AppUpdateError.mountFailed(copyOut)
            }
        } else if lower.hasSuffix(".zip") {
            let unzipDir = workDir.appendingPathComponent("unzipped", isDirectory: true)
            try FileManager.default.createDirectory(at: unzipDir, withIntermediateDirectories: true)
            let (unzipCode, unzipOut) = try runTool("/usr/bin/ditto", ["-xk", archiveURL.path, unzipDir.path])
            guard unzipCode == 0 else {
                throw AppUpdateError.mountFailed(unzipOut)
            }
            let foundApp = try findAppBundle(inside: unzipDir)
            try FileManager.default.moveItem(at: foundApp, to: stagedApp)
        } else {
            throw AppUpdateError.noAssetFound
        }

        _ = try? runTool("/usr/bin/xattr", ["-dr", "com.apple.quarantine", stagedApp.path])
        return stagedApp
    }

    nonisolated private static func findAppBundle(inside root: URL) throws -> URL {
        let preferred = root.appendingPathComponent("SessionsBridge.app", isDirectory: true)
        if FileManager.default.fileExists(atPath: preferred.path) {
            return preferred
        }
        let items = (try? FileManager.default.contentsOfDirectory(
            at: root,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )) ?? []
        if let first = items.first(where: { $0.pathExtension.lowercased() == "app" }) {
            return first
        }
        throw AppUpdateError.appNotFoundInArchive
    }

    nonisolated private static func verifyStagedApp(at stagedApp: URL, expectedBundleID: String?) throws {
        guard let bundle = Bundle(url: stagedApp) else {
            throw AppUpdateError.invalidBundle("Missing Info.plist.")
        }
        if let expected = expectedBundleID, !expected.isEmpty, bundle.bundleIdentifier != expected {
            throw AppUpdateError.invalidBundle(
                "Unexpected bundle identifier (\(bundle.bundleIdentifier ?? "unknown"))."
            )
        }
        let (code, output) = try runTool("/usr/bin/codesign", ["--verify", "--deep", "--strict", stagedApp.path])
        if code != 0 {
            throw AppUpdateError.invalidBundle(output.isEmpty ? "codesign exited with \(code)." : output)
        }
    }

    private static func resolveInstallDestination() -> URL {
        let running = Bundle.main.bundleURL
        let path = running.path
        let isDMGOrTranslocated = path.hasPrefix("/Volumes/")
            || path.contains("/AppTranslocation/")
            || running.pathExtension.lowercased() != "app"
        if isDMGOrTranslocated {
            return URL(fileURLWithPath: "/Applications/SessionsBridge.app", isDirectory: true)
        }
        return running
    }

    private static func launchInstallerAndTerminate(stagedApp: URL, targetApp: URL, workDir: URL) throws {
        let pid = ProcessInfo.processInfo.processIdentifier
        let scriptURL = workDir.appendingPathComponent("install_update.sh")
        let script = """
        #!/bin/sh
        TARGET="$1"
        STAGED="$2"
        WORKDIR="$3"
        PID="$4"
        BACKUP="${TARGET}.prev-$$"

        i=0
        while kill -0 "$PID" 2>/dev/null && [ $i -lt 150 ]; do
          sleep 0.1
          i=$((i+1))
        done

        mkdir -p "$(dirname "$TARGET")" || exit 1
        rm -rf "$BACKUP"
        if [ -e "$TARGET" ]; then
          mv "$TARGET" "$BACKUP" || exit 1
        fi

        if /usr/bin/ditto "$STAGED" "$TARGET"; then
          /usr/bin/xattr -dr com.apple.quarantine "$TARGET" >/dev/null 2>&1 || true
          rm -rf "$BACKUP" "$WORKDIR"
          /usr/bin/open -n "$TARGET"
          exit 0
        else
          if [ -e "$BACKUP" ]; then
            mv "$BACKUP" "$TARGET" >/dev/null 2>&1 || true
          fi
          exit 1
        fi
        """
        try script.write(to: scriptURL, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: scriptURL.path)

        let fm = FileManager.default
        let parentWritable = fm.isWritableFile(atPath: targetApp.deletingLastPathComponent().path)
        let targetWritable = !fm.fileExists(atPath: targetApp.path) || fm.isWritableFile(atPath: targetApp.path)

        if parentWritable && targetWritable {
            let helper = Process()
            helper.executableURL = URL(fileURLWithPath: "/bin/sh")
            helper.arguments = [scriptURL.path, targetApp.path, stagedApp.path, workDir.path, String(pid)]
            helper.standardInput = FileHandle.nullDevice
            helper.standardOutput = FileHandle.nullDevice
            helper.standardError = FileHandle.nullDevice
            try helper.run()
            NSApp.terminate(nil)
            return
        }

        // Destination (e.g. /Applications on a non-admin account) requires elevation.
        let cmd = "\"\(escapeShell(scriptURL.path))\" \"\(escapeShell(targetApp.path))\" \"\(escapeShell(stagedApp.path))\" \"\(escapeShell(workDir.path))\" \(pid) >/dev/null 2>&1 &"
        let appleSource = "do shell script \"\(escapeAppleScript(cmd))\" with administrator privileges"
        var errInfo: NSDictionary?
        guard let appleScript = NSAppleScript(source: appleSource) else {
            throw AppUpdateError.installFailed("Could not initialize administrator prompt.")
        }
        appleScript.executeAndReturnError(&errInfo)
        if let errInfo {
            let msg = (errInfo[NSAppleScript.errorMessage] as? String) ?? "Authorization cancelled."
            throw AppUpdateError.installFailed(msg)
        }
        NSApp.terminate(nil)
    }

    private static func escapeShell(_ s: String) -> String {
        s.replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
            .replacingOccurrences(of: "$", with: "\\$")
            .replacingOccurrences(of: "`", with: "\\`")
    }

    private static func escapeAppleScript(_ s: String) -> String {
        s.replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
    }
}

private extension String {
    var nonEmpty: String? { isEmpty ? nil : self }
}
