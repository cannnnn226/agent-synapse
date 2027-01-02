import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

// MARK: - 结构化 JSON 数据模型

struct PermissionReport: Codable {
    let accessibility: Bool
    let screenRecording: Bool
    let ready: Bool
    let guidance: [String]
}

struct IdleReport: Codable {
    let ok: Bool
    let idleSeconds: Double
    let keyboardIdleSeconds: Double
    let mouseIdleSeconds: Double
    let waitedSeconds: Double
    let timedOut: Bool
}

struct RectDTO: Codable, Equatable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double

    init(_ rect: CGRect) {
        self.x = Double(round(rect.origin.x * 10) / 10)
        self.y = Double(round(rect.origin.y * 10) / 10)
        self.width = Double(round(rect.size.width * 10) / 10)
        self.height = Double(round(rect.size.height * 10) / 10)
    }
}

struct WindowDTO: Codable, Equatable {
    let windowId: UInt32
    let pid: Int32
    let app: String
    let title: String
    let frame: RectDTO
    let layer: Int
    let isOnScreen: Bool
    let displayIndex: Int
}

struct AXNodeDTO: Codable {
    let role: String
    let subrole: String?
    let title: String?
    let description: String?
    let placeholder: String?
    let valuePreview: String?
    let valueLength: Int?
    let focused: Bool?
    let enabled: Bool?
    let frame: RectDTO?
    let children: [AXNodeDTO]?
}

struct InputSummaryDTO: Codable {
    let role: String
    let title: String?
    let placeholder: String?
    let length: Int
    let preview: String
    let focused: Bool
    let frame: RectDTO?
}

struct DraftCheckDTO: Codable {
    let ok: Bool
    let app: String
    let pid: Int32
    let focusedRole: String?
    let textAreasFound: Int
    let nonEmptyInputs: [InputSummaryDTO]
    let allEmpty: Bool
}

struct ActionResultDTO: Codable {
    let ok: Bool
    let action: String
    let detail: String?
    let app: String?
    let pid: Int32?
    let path: String?
    let sessionSwitched: Bool?
    let originalSessionRestored: Bool?
    let restoreVerified: Bool?
    let originalSessionLabel: String?
    let switchDecision: String?
    let restoreDetail: String?
    let readbackFailure: AXTreeReader.ReadbackFailure?

    init(
        ok: Bool,
        action: String,
        detail: String?,
        app: String?,
        pid: Int32?,
        path: String?,
        sessionSwitched: Bool? = nil,
        originalSessionRestored: Bool? = nil,
        restoreVerified: Bool? = nil,
        originalSessionLabel: String? = nil,
        switchDecision: String? = nil,
        restoreDetail: String? = nil,
        readbackFailure: AXTreeReader.ReadbackFailure? = nil
    ) {
        self.ok = ok
        self.action = action
        self.detail = detail
        self.app = app
        self.pid = pid
        self.path = path
        self.sessionSwitched = sessionSwitched
        self.originalSessionRestored = originalSessionRestored
        self.restoreVerified = restoreVerified
        self.originalSessionLabel = originalSessionLabel
        self.switchDecision = switchDecision
        self.restoreDetail = restoreDetail
        self.readbackFailure = readbackFailure
    }
}

// MARK: - 权限检测

enum Permissions {
    static func check(prompt: Bool = false) -> PermissionReport {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: prompt] as CFDictionary
        let ax = AXIsProcessTrustedWithOptions(opts)
        let screen = CGPreflightScreenCaptureAccess()
        if prompt && !screen {
            _ = CGRequestScreenCaptureAccess()
        }
        var tips: [String] = []
        if !ax {
            tips.append("请在「系统设置 → 隐私与安全性 → 辅助功能」中勾选 AgentSynapse.app（或当前终端宿主）。")
        }
        if !screen {
            tips.append("请在「系统设置 → 隐私与安全性 → 屏幕录制」中勾选 AgentSynapse.app（或当前终端宿主）。")
        }
        return PermissionReport(accessibility: ax, screenRecording: screen, ready: ax && screen, guidance: tips)
    }
}

// MARK: - 用户键鼠空闲检测（绝不在打字瞬间抢焦点）

enum IdleDetector {
    static func currentSnapshot() -> (overall: Double, keyboard: Double, mouse: Double) {
        let state = CGEventSourceStateID.combinedSessionState
        let keyDown = CGEventSource.secondsSinceLastEventType(state, eventType: .keyDown)
        let mouseMove = CGEventSource.secondsSinceLastEventType(state, eventType: .mouseMoved)
        let leftDown = CGEventSource.secondsSinceLastEventType(state, eventType: .leftMouseDown)
        let rightDown = CGEventSource.secondsSinceLastEventType(state, eventType: .rightMouseDown)
        let scroll = CGEventSource.secondsSinceLastEventType(state, eventType: .scrollWheel)
        let mouse = min(mouseMove, min(leftDown, min(rightDown, scroll)))
        let overall = min(keyDown, mouse)
        return (
            overall: round(max(overall, 0) * 100) / 100,
            keyboard: round(max(keyDown, 0) * 100) / 100,
            mouse: round(max(mouse, 0) * 100) / 100
        )
    }

    static func reportNow() -> IdleReport {
        let snap = currentSnapshot()
        return IdleReport(ok: true, idleSeconds: snap.overall, keyboardIdleSeconds: snap.keyboard,
                          mouseIdleSeconds: snap.mouse, waitedSeconds: 0, timedOut: false)
    }

    /// 最多等待 timeout 秒，直到用户键鼠连续空闲达到 minIdle 秒；若用户一直忙则返回 timedOut=true。
    static func waitUntilIdle(minIdle: Double, timeout: Double,
                              poll: () -> (overall: Double, keyboard: Double, mouse: Double) = currentSnapshot) -> IdleReport {
        let start = Date()
        let clampedMin = max(minIdle, 0)
        let clampedTimeout = max(timeout, 0)
        while true {
            let snap = poll()
            let waited = round(Date().timeIntervalSince(start) * 100) / 100
            if snap.overall >= clampedMin {
                return IdleReport(ok: true, idleSeconds: snap.overall, keyboardIdleSeconds: snap.keyboard,
                                  mouseIdleSeconds: snap.mouse, waitedSeconds: waited, timedOut: false)
            }
            if waited >= clampedTimeout {
                return IdleReport(ok: false, idleSeconds: snap.overall, keyboardIdleSeconds: snap.keyboard,
                                  mouseIdleSeconds: snap.mouse, waitedSeconds: waited, timedOut: true)
            }
            usleep(120_000)
        }
    }
}

// MARK: - 窗口枚举与定位

enum WindowInspector {
    static func list(appFilter: String? = nil, titleFilter: String? = nil, includeEmptyTitle: Bool = false) -> [WindowDTO] {
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let rawList = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        let screens = NSScreen.screens
        var results: [WindowDTO] = []

        let matchingKnownPids: Set<Int32>? = {
            guard let f = appFilter, !f.isEmpty, let expectedBid = expectedBundleId(forAppName: f) else {
                return nil
            }
            let pids = NSWorkspace.shared.runningApplications
                .filter {
                    !$0.isTerminated
                        && Darwin.kill($0.processIdentifier, 0) == 0
                        && ($0.bundleIdentifier ?? "").caseInsensitiveCompare(expectedBid) == .orderedSame
                }
                .map(\.processIdentifier)
            return Set(pids)
        }()
        let resolvedFilterPid: Int32? = {
            guard let f = appFilter, !f.isEmpty else { return nil }
            return resolveApp(name: f, pid: nil)?.processIdentifier
        }()

        for info in rawList {
            let layer = info[kCGWindowLayer as String] as? Int ?? 0
            guard layer == 0 else { continue }
            guard let appName = info[kCGWindowOwnerName as String] as? String,
                  let pid = info[kCGWindowOwnerPID as String] as? Int32,
                  let wid = info[kCGWindowNumber as String] as? UInt32 else {
                continue
            }
            let title = info[kCGWindowName as String] as? String ?? ""
            if !includeEmptyTitle && title.isEmpty && appFilter == nil {
                continue
            }
            guard let boundsDict = info[kCGWindowBounds as String] as? [String: Any],
                  let rect = CGRect(dictionaryRepresentation: boundsDict as CFDictionary),
                  rect.width >= 40, rect.height >= 40 else {
                continue
            }
            let onScreen = (info[kCGWindowIsOnscreen as String] as? Bool) ?? true
            let displayIdx = displayIndex(forTopLeftRect: rect, screens: screens)
            let dto = WindowDTO(
                windowId: wid,
                pid: pid,
                app: appName,
                title: title,
                frame: RectDTO(rect),
                layer: layer,
                isOnScreen: onScreen,
                displayIndex: displayIdx
            )
            if let validPids = matchingKnownPids {
                // 对已知内置宿主严格按真实 CFBundleIdentifier 校验所属进程，拒绝同名假宿主窗口混入
                if validPids.contains(dto.pid) && matches(dto, appFilter: nil, titleFilter: titleFilter) {
                    results.append(dto)
                }
            } else if matches(dto, appFilter: appFilter, titleFilter: titleFilter)
                || (resolvedFilterPid != nil && dto.pid == resolvedFilterPid && matches(dto, appFilter: nil, titleFilter: titleFilter)) {
                results.append(dto)
            }
        }
        return results
    }

    static func matches(_ window: WindowDTO, appFilter: String?, titleFilter: String?) -> Bool {
        if let appFilter, !appFilter.isEmpty {
            if !window.app.localizedCaseInsensitiveContains(appFilter) { return false }
        }
        if let titleFilter, !titleFilter.isEmpty {
            if !window.title.localizedCaseInsensitiveContains(titleFilter) { return false }
        }
        return true
    }

    private static func displayIndex(forTopLeftRect rect: CGRect, screens: [NSScreen]) -> Int {
        guard let primary = screens.first else { return 0 }
        let pt = NSPoint(x: rect.midX, y: primary.frame.height - rect.midY)
        for (idx, s) in screens.enumerated() {
            if s.frame.contains(pt) { return idx }
        }
        return 0
    }

    private static let knownBundleIds: [String: String] = [
        "antigravity": "com.google.antigravity",
        "chatgpt": "com.openai.codex",
        "codex": "com.openai.codex",
        "zcode": "dev.zcode.app",
        "claude": "com.anthropic.claudefordesktop",
        "grok build": "com.todesktop.230313mzl4w4u92",
        "cursor": "com.todesktop.230313mzl4w4u92",
        "devin": "com.exafunction.windsurf",
        "windsurf": "com.exafunction.windsurf",
    ]

    static func expectedBundleId(forAppName name: String) -> String? {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !trimmed.isEmpty else { return nil }
        let normalized = trimmed.hasSuffix(".app") ? String(trimmed.dropLast(4)) : trimmed
        return knownBundleIds[normalized]
    }

    static func isPidAlive(_ pid: Int32) -> Bool {
        guard pid > 0 else { return false }
        if Darwin.kill(pid, 0) == 0 {
            return true
        }
        return errno == EPERM
    }

    static func appMatchesName(_ app: NSRunningApplication, name: String) -> Bool {
        let clean = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return true }
        let bid = app.bundleIdentifier ?? ""
        // 已知宿主必须严格匹配权威 CFBundleIdentifier，严禁将同名假宿主或无 Bundle ID 进程误认为真实宿主
        if let expectedBid = expectedBundleId(forAppName: clean) {
            return !bid.isEmpty && bid.caseInsensitiveCompare(expectedBid) == .orderedSame
        }
        let loc = app.localizedName ?? ""
        let bundleBase = app.bundleURL?.deletingPathExtension().lastPathComponent ?? ""
        let exeBase = app.executableURL?.lastPathComponent ?? ""
        let cleanBase = clean.lowercased().hasSuffix(".app") ? String(clean.dropLast(4)) : clean
        if loc.caseInsensitiveCompare(cleanBase) == .orderedSame
            || bundleBase.caseInsensitiveCompare(cleanBase) == .orderedSame
            || exeBase.caseInsensitiveCompare(cleanBase) == .orderedSame {
            return true
        }
        return loc.localizedCaseInsensitiveContains(cleanBase)
            || bundleBase.localizedCaseInsensitiveContains(cleanBase)
            || bid.localizedCaseInsensitiveContains(cleanBase)
    }

    static func resolveApp(name: String?, pid: Int32?) -> NSRunningApplication? {
        if let pid, pid > 0 {
            guard isPidAlive(pid),
                  let app = NSRunningApplication(processIdentifier: pid),
                  !app.isTerminated else {
                return nil
            }
            if let name, !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                guard appMatchesName(app, name: name) else {
                    return nil
                }
            }
            return app
        }
        guard let name, !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        let apps = NSWorkspace.shared.runningApplications.filter {
            $0.activationPolicy != .prohibited && !$0.isTerminated && isPidAlive($0.processIdentifier)
        }
        if let expectedBid = expectedBundleId(forAppName: name) {
            return apps.first(where: { ($0.bundleIdentifier ?? "").caseInsensitiveCompare(expectedBid) == .orderedSame })
        }
        let cleanBase = name.lowercased().hasSuffix(".app") ? String(name.dropLast(4)) : name
        if let exact = apps.first(where: {
            ($0.localizedName ?? "").caseInsensitiveCompare(cleanBase) == .orderedSame
                || ($0.bundleURL?.deletingPathExtension().lastPathComponent ?? "").caseInsensitiveCompare(cleanBase) == .orderedSame
        }) {
            return exact
        }
        return apps.first(where: { appMatchesName($0, name: name) })
    }
}
