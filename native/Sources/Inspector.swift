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
            if matches(dto, appFilter: appFilter, titleFilter: titleFilter)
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

    static func resolveApp(name: String?, pid: Int32?) -> NSRunningApplication? {
        if let pid, pid > 0 {
            return NSRunningApplication(processIdentifier: pid)
        }
        guard let name, !name.isEmpty else { return nil }
        let apps = NSWorkspace.shared.runningApplications.filter { $0.activationPolicy != .prohibited }
        if let exact = apps.first(where: {
            ($0.localizedName ?? "").caseInsensitiveCompare(name) == .orderedSame
                || ($0.bundleURL?.deletingPathExtension().lastPathComponent ?? "").caseInsensitiveCompare(name) == .orderedSame
        }) {
            return exact
        }
        return apps.first(where: {
            ($0.localizedName ?? "").localizedCaseInsensitiveContains(name)
                || ($0.bundleURL?.deletingPathExtension().lastPathComponent ?? "").localizedCaseInsensitiveContains(name)
                || ($0.bundleIdentifier ?? "").localizedCaseInsensitiveContains(name)
        })
    }
}
