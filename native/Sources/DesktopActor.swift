import AppKit
import ApplicationServices
import Carbon.HIToolbox
import CoreGraphics
import Darwin
import Foundation

@_silgen_name("flock")
private func synapseFlock(_ fd: Int32, _ op: Int32) -> Int32

// MARK: - 原生键鼠操控、无损剪贴板粘贴、窗口聚焦与无声截屏

enum KeySpec {
    struct Parsed: Equatable {
        let keyCode: CGKeyCode
        let flags: CGEventFlags
    }

    private static let keyCodes: [String: CGKeyCode] = [
        "a": CGKeyCode(kVK_ANSI_A), "b": CGKeyCode(kVK_ANSI_B), "c": CGKeyCode(kVK_ANSI_C),
        "d": CGKeyCode(kVK_ANSI_D), "e": CGKeyCode(kVK_ANSI_E), "f": CGKeyCode(kVK_ANSI_F),
        "g": CGKeyCode(kVK_ANSI_G), "h": CGKeyCode(kVK_ANSI_H), "i": CGKeyCode(kVK_ANSI_I),
        "j": CGKeyCode(kVK_ANSI_J), "k": CGKeyCode(kVK_ANSI_K), "l": CGKeyCode(kVK_ANSI_L),
        "m": CGKeyCode(kVK_ANSI_M), "n": CGKeyCode(kVK_ANSI_N), "o": CGKeyCode(kVK_ANSI_O),
        "p": CGKeyCode(kVK_ANSI_P), "q": CGKeyCode(kVK_ANSI_Q), "r": CGKeyCode(kVK_ANSI_R),
        "s": CGKeyCode(kVK_ANSI_S), "t": CGKeyCode(kVK_ANSI_T), "u": CGKeyCode(kVK_ANSI_U),
        "v": CGKeyCode(kVK_ANSI_V), "w": CGKeyCode(kVK_ANSI_W), "x": CGKeyCode(kVK_ANSI_X),
        "y": CGKeyCode(kVK_ANSI_Y), "z": CGKeyCode(kVK_ANSI_Z),
        "0": CGKeyCode(kVK_ANSI_0), "1": CGKeyCode(kVK_ANSI_1), "2": CGKeyCode(kVK_ANSI_2),
        "3": CGKeyCode(kVK_ANSI_3), "4": CGKeyCode(kVK_ANSI_4), "5": CGKeyCode(kVK_ANSI_5),
        "6": CGKeyCode(kVK_ANSI_6), "7": CGKeyCode(kVK_ANSI_7), "8": CGKeyCode(kVK_ANSI_8),
        "9": CGKeyCode(kVK_ANSI_9),
        "return": CGKeyCode(kVK_Return), "enter": CGKeyCode(kVK_Return),
        "tab": CGKeyCode(kVK_Tab), "space": CGKeyCode(kVK_Space),
        "backspace": CGKeyCode(kVK_Delete), "delete": CGKeyCode(kVK_ForwardDelete),
        "escape": CGKeyCode(kVK_Escape), "esc": CGKeyCode(kVK_Escape),
        "left": CGKeyCode(kVK_LeftArrow), "right": CGKeyCode(kVK_RightArrow),
        "up": CGKeyCode(kVK_UpArrow), "down": CGKeyCode(kVK_DownArrow),
    ]

    static func parse(_ combo: String) -> Parsed? {
        let parts = combo.lowercased().split(separator: "+").map { String($0).trimmingCharacters(in: .whitespaces) }
        guard !parts.isEmpty else { return nil }
        var flags: CGEventFlags = []
        var keyName: String?

        for part in parts {
            switch part {
            case "cmd", "command", "meta", "super": flags.insert(.maskCommand)
            case "ctrl", "control": flags.insert(.maskControl)
            case "alt", "opt", "option": flags.insert(.maskAlternate)
            case "shift": flags.insert(.maskShift)
            default:
                guard keyName == nil else { return nil }
                keyName = part
            }
        }
        guard let name = keyName, let code = keyCodes[name] else { return nil }
        return Parsed(keyCode: code, flags: flags)
    }
}

struct ClipboardSnapshot {
    let items: [[NSPasteboard.PasteboardType: Data]]

    static func capture(from pb: NSPasteboard = .general) -> ClipboardSnapshot {
        let saved: [[NSPasteboard.PasteboardType: Data]] = (pb.pasteboardItems ?? []).map { item in
            var dict: [NSPasteboard.PasteboardType: Data] = [:]
            for type in item.types {
                if let data = item.data(forType: type) {
                    dict[type] = data
                }
            }
            return dict
        }
        return ClipboardSnapshot(items: saved)
    }

    func restore(to pb: NSPasteboard = .general) {
        pb.clearContents()
        guard !items.isEmpty else { return }
        let pbItems: [NSPasteboardItem] = items.map { dict in
            let item = NSPasteboardItem()
            for (type, data) in dict {
                item.setData(data, forType: type)
            }
            return item
        }
        pb.writeObjects(pbItems)
    }
}

enum DesktopActor {
    static func focus(appName: String?, pid: Int32?, titleContains: String?) -> ActionResultDTO {
        guard let app = WindowInspector.resolveApp(name: appName, pid: pid) else {
            return ActionResultDTO(ok: false, action: "focus", detail: "app_not_running", app: appName, pid: pid, path: nil)
        }
        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        var activated = app.isActive || app.activate(options: [.activateIgnoringOtherApps])
        if !activated {
            // macOS 14+ 后台守护进程调用 activate 可能被拒绝，改用 AX kAXFrontmostAttribute + open 兜底
            if AXUIElementSetAttributeValue(axApp, kAXFrontmostAttribute as CFString, kCFBooleanTrue) == .success {
                activated = true
            } else if let bundleURL = app.bundleURL {
                let proc = Process()
                proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
                proc.arguments = [bundleURL.path]
                try? proc.run()
                proc.waitUntilExit()
                activated = (proc.terminationStatus == 0)
            }
        }
        var ref: CFTypeRef?
        if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &ref) == .success,
           let windows = ref as? [AXUIElement], !windows.isEmpty {
            if let titleFilter = titleContains, !titleFilter.isEmpty {
                var matchedWin: AXUIElement?
                for win in windows {
                    var tRef: CFTypeRef?
                    if AXUIElementCopyAttributeValue(win, kAXTitleAttribute as CFString, &tRef) == .success,
                       let title = tRef as? String,
                       title.localizedCaseInsensitiveContains(titleFilter) {
                        matchedWin = win
                        break
                    }
                }
                guard let hit = matchedWin else {
                    return ActionResultDTO(
                        ok: false,
                        action: "focus",
                        detail: "window_title_not_matched",
                        app: app.localizedName,
                        pid: app.processIdentifier,
                        path: nil
                    )
                }
                AXUIElementPerformAction(hit, kAXRaiseAction as CFString)
            } else {
                // 优先抬起最大面积的标准窗口，避免命中 ChatGPT 的 Computer Use 小浮窗
                let bestWin = windows.max { a, b in
                    func score(_ w: AXUIElement) -> Double {
                        var subRef: CFTypeRef?
                        let isStd = (AXUIElementCopyAttributeValue(w, kAXSubroleAttribute as CFString, &subRef) == .success
                            && (subRef as? String) == "AXStandardWindow") ? 1_000_000.0 : 0.0
                        var szRef: CFTypeRef?
                        var sz = CGSize.zero
                        if AXUIElementCopyAttributeValue(w, kAXSizeAttribute as CFString, &szRef) == .success, let v = szRef {
                            AXValueGetValue(v as! AXValue, .cgSize, &sz)
                        }
                        return isStd + Double(sz.width * sz.height)
                    }
                    return score(a) < score(b)
                } ?? windows[0]
                AXUIElementPerformAction(bestWin, kAXRaiseAction as CFString)
            }
        }
        usleep(160_000)
        let ok = activated || app.isActive
        return ActionResultDTO(ok: ok, action: "focus", detail: ok ? "focused" : "activate_failed",
                               app: app.localizedName, pid: app.processIdentifier, path: nil)
    }

    /// 进程定向按键（CGEvent.postToPid）：直接投递给目标 PID，不激活窗口、不抢全局焦点
    static func sendKeyToPid(_ combo: String, pid: Int32, beforePost: () -> Bool = { true }) -> ActionResultDTO {
        guard let parsed = KeySpec.parse(combo) else {
            return ActionResultDTO(ok: false, action: "key", detail: "invalid_key_combo:\(combo)", app: nil, pid: pid, path: nil)
        }
        guard let src = CGEventSource(stateID: .hidSystemState),
              let down = CGEvent(keyboardEventSource: src, virtualKey: parsed.keyCode, keyDown: true),
              let up = CGEvent(keyboardEventSource: src, virtualKey: parsed.keyCode, keyDown: false) else {
            return ActionResultDTO(ok: false, action: "key", detail: "cgevent_create_failed", app: nil, pid: pid, path: nil)
        }
        down.flags = parsed.flags
        up.flags = parsed.flags
        guard beforePost() else {
            return ActionResultDTO(ok: false, action: "key", detail: "key_guard_rejected", app: nil, pid: nil, path: nil)
        }
        down.postToPid(pid)
        usleep(25_000)
        up.postToPid(pid)
        return ActionResultDTO(ok: true, action: "key", detail: "postToPid:\(combo)", app: nil, pid: pid, path: nil)
    }

    /// 向目标 PID 定向发送单个安全 Unicode 块（清零修饰键，仅在 keyDown 设 Unicode，拒绝混入原始换行符）
    static func typeChunkToPid(_ chunk: String, pid: Int32, beforePost: () -> Bool = { true }) -> Bool {
        guard !chunk.isEmpty else { return true }
        guard !chunk.contains("\n") && !chunk.contains("\r") else { return false }
        guard let src = CGEventSource(stateID: .hidSystemState) else { return false }
        var slice = Array(chunk.utf16)
        guard let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
              let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) else {
            return false
        }
        down.flags = []
        up.flags = []
        down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
        guard beforePost() else { return false }
        down.postToPid(pid)
        usleep(12_000)
        up.postToPid(pid)
        usleep(12_000)
        return true
    }

    /// 进程定向 Unicode 文本投递（CGEvent.keyboardSetUnicodeString + postToPid，不抢焦点、不碰剪贴板、不劈裂代理对）
    static func typeUnicodeToPid(_ text: String, pid: Int32) -> Bool {
        for step in SkyLightDriver.buildTypingSteps(text, maxUTF16Units: 16) {
            if step == "\n" {
                guard sendKeyToPid("shift+return", pid: pid).ok else { return false }
                usleep(30_000)
            } else {
                guard typeChunkToPid(step, pid: pid) else { return false }
            }
        }
        return true
    }

    static func sendKey(_ combo: String, beforePost: () -> Bool = { true }) -> ActionResultDTO {
        guard let parsed = KeySpec.parse(combo) else {
            return ActionResultDTO(ok: false, action: "key", detail: "invalid_key_combo:\(combo)", app: nil, pid: nil, path: nil)
        }
        guard let src = CGEventSource(stateID: .hidSystemState),
              let down = CGEvent(keyboardEventSource: src, virtualKey: parsed.keyCode, keyDown: true),
              let up = CGEvent(keyboardEventSource: src, virtualKey: parsed.keyCode, keyDown: false) else {
            return ActionResultDTO(ok: false, action: "key", detail: "cgevent_create_failed", app: nil, pid: nil, path: nil)
        }
        down.flags = parsed.flags
        up.flags = parsed.flags
        guard beforePost() else {
            return ActionResultDTO(ok: false, action: "key", detail: "key_guard_rejected", app: nil, pid: nil, path: nil)
        }
        down.post(tap: .cghidEventTap)
        usleep(25_000)
        up.post(tap: .cghidEventTap)
        return ActionResultDTO(ok: true, action: "key", detail: combo, app: nil, pid: nil, path: nil)
    }

    static func click(x: Double, y: Double, right: Bool, doubleClick: Bool) -> ActionResultDTO {
        let pt = CGPoint(x: x, y: y)
        guard let src = CGEventSource(stateID: .hidSystemState) else {
            return ActionResultDTO(ok: false, action: "click", detail: "cgevent_source_failed", app: nil, pid: nil, path: nil)
        }
        let downType: CGEventType = right ? .rightMouseDown : .leftMouseDown
        let upType: CGEventType = right ? .rightMouseUp : .leftMouseUp
        let button: CGMouseButton = right ? .right : .left

        if let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
            move.post(tap: .cghidEventTap)
            usleep(20_000)
        }

        let clicks = doubleClick ? 2 : 1
        for i in 1...clicks {
            guard let down = CGEvent(mouseEventSource: src, mouseType: downType, mouseCursorPosition: pt, mouseButton: button),
                  let up = CGEvent(mouseEventSource: src, mouseType: upType, mouseCursorPosition: pt, mouseButton: button) else {
                return ActionResultDTO(ok: false, action: "click", detail: "cgevent_click_failed", app: nil, pid: nil, path: nil)
            }
            down.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            up.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            down.post(tap: .cghidEventTap)
            usleep(25_000)
            up.post(tap: .cghidEventTap)
            if i < clicks { usleep(40_000) }
        }
        return ActionResultDTO(ok: true, action: "click", detail: "\(Int(x)),\(Int(y))", app: nil, pid: nil, path: nil)
    }

    static func pasteText(_ text: String, preserveClipboard: Bool = true, beforePaste: () -> Bool = { true }) -> ActionResultDTO {
        let pb = NSPasteboard.general
        let saved = preserveClipboard ? ClipboardSnapshot.capture(from: pb) : nil
        pb.clearContents()
        let cleared = pb.changeCount
        guard pb.setString(text, forType: .string) else {
            if let saved, pb.changeCount == cleared { saved.restore(to: pb) }
            return ActionResultDTO(ok: false, action: "paste", detail: "pasteboard_write_failed", app: nil, pid: nil, path: nil)
        }
        let changeCountAfterSet = pb.changeCount
        usleep(40_000)
        // 若在发送 Cmd+V 前用户已并发复制新内容，立即中止粘贴，绝不把用户剪贴板内容贴进输入框
        if pb.changeCount != changeCountAfterSet {
            return ActionResultDTO(ok: false, action: "paste", detail: "clipboard_changed_before_paste", app: nil, pid: nil, path: nil)
        }
        let keyRes = sendKey("cmd+v") { beforePaste() && pb.changeCount == changeCountAfterSet }
        usleep(180_000)
        // 仅当剪贴板未被用户并发复制改写时才还原，绝不覆盖用户新复制的内容
        if let saved, pb.changeCount == changeCountAfterSet {
            saved.restore(to: pb)
        }
        return ActionResultDTO(ok: keyRes.ok, action: "paste", detail: keyRes.ok ? "bytes=\(text.utf8.count)" : keyRes.detail, app: nil, pid: nil, path: nil)
    }

    static func screenshot(windowId: UInt32?, displayIndex: Int?, outPath: String) -> ActionResultDTO {
        let url = URL(fileURLWithPath: outPath)
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)

        var args = ["-x", "-o"]
        if let wid = windowId {
            args.append(contentsOf: ["-l", String(wid)])
        } else if let disp = displayIndex {
            args.append(contentsOf: ["-D", String(disp + 1)])
        }
        args.append(outPath)

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
        proc.arguments = args
        proc.standardInput = FileHandle.nullDevice
        proc.standardOutput = Pipe()
        proc.standardError = Pipe()
        do {
            try proc.run()
            proc.waitUntilExit()
        } catch {
            return ActionResultDTO(ok: false, action: "screenshot", detail: error.localizedDescription, app: nil, pid: nil, path: nil)
        }
        let ok = proc.terminationStatus == 0 && FileManager.default.fileExists(atPath: outPath)
        return ActionResultDTO(ok: ok, action: "screenshot", detail: ok ? "captured" : "screencapture_failed",
                               app: nil, pid: nil, path: ok ? outPath : nil)
    }

    struct LaunchAppResultDTO: Codable {
        let ok: Bool
        let action: String
        let app: String
        let pid: Int32?
        let launched: Bool
        let alreadyRunning: Bool
        let windowCount: Int
        let composerReady: Bool
        let frontmostBefore: String
        let frontmostAfter: String
        let focusStolen: Bool
        let activationObserved: Bool
        let expectedBundleId: String
        let observedBundleId: String
        let elapsedMs: Int
        let detail: String
        let guidance: String?

        init(
            ok: Bool,
            action: String,
            app: String,
            pid: Int32?,
            launched: Bool,
            alreadyRunning: Bool,
            windowCount: Int,
            composerReady: Bool,
            frontmostBefore: String,
            frontmostAfter: String,
            focusStolen: Bool,
            activationObserved: Bool,
            expectedBundleId: String,
            observedBundleId: String,
            elapsedMs: Int,
            detail: String,
            guidance: String? = nil
        ) {
            self.ok = ok
            self.action = action
            self.app = app
            self.pid = pid
            self.launched = launched
            self.alreadyRunning = alreadyRunning
            self.windowCount = windowCount
            self.composerReady = composerReady
            self.frontmostBefore = frontmostBefore
            self.frontmostAfter = frontmostAfter
            self.focusStolen = focusStolen
            self.activationObserved = activationObserved
            self.expectedBundleId = expectedBundleId
            self.observedBundleId = observedBundleId
            self.elapsedMs = elapsedMs
            self.detail = detail
            self.guidance = guidance
        }
    }

    struct LaunchRunningCandidate {
        let pid: Int32
        let localizedName: String
        let bundleId: String
    }

    struct LaunchBundleInspection {
        let found: Bool
        let observedBundleId: String
        let hasPackagedSelfActivationRisk: Bool
        let riskGuidance: String?
    }

    struct LaunchSpawnOutcome {
        let pid: Int32?
        let localizedName: String
        let bundleId: String
        let errorMessage: String?
    }

    struct LaunchComposerPrepOutcome {
        let ready: Bool
        let switched: Bool
        let detail: String
    }

    struct LaunchFlowHooks {
        let frontmostSnapshot: () -> (name: String, pid: Int32)
        let resolveRunningCandidate: () -> LaunchRunningCandidate?
        let isPidAlive: (Int32) -> Bool
        let isPidHidden: (Int32) -> Bool
        let unhidePid: (Int32) -> Void
        let ensureAccessibility: (Int32) -> Void
        let countWindows: (Int32) -> Int
        let inspectBundle: () -> LaunchBundleInspection
        let setTrackedPid: (Int32) -> Void
        let readActivationObserved: () -> Bool
        let openApplication: () -> LaunchSpawnOutcome
        let prepareComposer: (Int32, String, Bool) -> LaunchComposerPrepOutcome
        let pollStep: (Double) -> Void
        let nowMs: () -> Int
    }

    /// 生产冷启动决策与状态机核心（纯 Foundation 类型依赖，同时由真实 AgentSynapse.app 与隔离原生决策套件直接编译执行）。
    static func evaluateAndExecuteLaunch(
        appName: String,
        expectedBundleId: String,
        isolatedLaunch: Bool,
        waitWindowSeconds: Double,
        noActivate: Bool,
        allowSelfActivate: Bool,
        needComposerWait: Bool,
        hooks: LaunchFlowHooks,
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil,
        preflightBlockReason: (() -> String?)? = nil
    ) -> LaunchAppResultDTO {
        let startMs = hooks.nowMs()
        let front0 = hooks.frontmostSnapshot()
        let frontBeforeName = front0.name
        let frontBeforePid = front0.pid
        let strictNoFocus = noActivate && !allowSelfActivate

        func elapsed() -> Int {
            max(0, hooks.nowMs() - startMs)
        }

        func currentPreLaunchBlockReason() -> String? {
            if let reason = preflightBlockReason?(), !reason.isEmpty {
                return reason
            }
            if let cancel = shouldCancel, cancel() {
                return "preflight_cancelled"
            }
            if let dl = deadline, Date() >= dl {
                return "preflight_timeout"
            }
            return nil
        }

        func abortedLaunchResult(
            detail: String,
            resolvedApp: String = appName,
            pid: Int32? = nil,
            launched: Bool = false,
            alreadyRunning: Bool = false,
            windowCount: Int = 0,
            expectedBid: String = expectedBundleId,
            observedBid: String = "",
            focusStolen: Bool = false,
            activationObserved: Bool = false
        ) -> LaunchAppResultDTO {
            LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: resolvedApp,
                pid: pid,
                launched: launched,
                alreadyRunning: alreadyRunning,
                windowCount: windowCount,
                composerReady: false,
                frontmostBefore: frontBeforeName,
                frontmostAfter: hooks.frontmostSnapshot().name,
                focusStolen: focusStolen,
                activationObserved: activationObserved,
                expectedBundleId: expectedBid,
                observedBundleId: observedBid,
                elapsedMs: elapsed(),
                detail: detail
            )
        }

        // 0. 入口写前/冷启前截止时间与取消门禁：已过期、已取消或调用方失联时 0 解析、0 启动、0 夺焦
        if let reason = currentPreLaunchBlockReason() {
            return abortedLaunchResult(detail: reason)
        }

        // 1. 先核验已运行实例（兼顾检查期间进程消失与已运行但无窗口场景）
        var windowlessExisting: LaunchRunningCandidate? = nil
        if !isolatedLaunch, let existing = hooks.resolveRunningCandidate(), hooks.isPidAlive(existing.pid) {
            // 若该已知宿主在运行态发现 bundleId 不匹配（防御注入或覆盖），直接拒绝
            if !expectedBundleId.isEmpty && !existing.bundleId.isEmpty
                && existing.bundleId.caseInsensitiveCompare(expectedBundleId) != .orderedSame {
                return LaunchAppResultDTO(
                    ok: false,
                    action: "launch-app",
                    app: existing.localizedName,
                    pid: nil,
                    launched: false,
                    alreadyRunning: false,
                    windowCount: 0,
                    composerReady: false,
                    frontmostBefore: frontBeforeName,
                    frontmostAfter: hooks.frontmostSnapshot().name,
                    focusStolen: false,
                    activationObserved: false,
                    expectedBundleId: expectedBundleId,
                    observedBundleId: existing.bundleId,
                    elapsedMs: elapsed(),
                    detail: "bundle_mismatch"
                )
            }
            let initialWins = hooks.countWindows(existing.pid)
            // 计数后再次复核进程存活，避免进程在检查中途退出却被当成已运行
            if hooks.isPidAlive(existing.pid) {
                if initialWins > 0 {
                    hooks.setTrackedPid(existing.pid)
                    let resolvedName = existing.localizedName.isEmpty ? appName : existing.localizedName
                    let obsBid = existing.bundleId.isEmpty ? expectedBundleId : existing.bundleId
                    var cReady = true
                    var cDet = "already_running"
                    if needComposerWait {
                        if let reason = currentPreLaunchBlockReason() {
                            return abortedLaunchResult(
                                detail: reason,
                                resolvedApp: resolvedName,
                                pid: existing.pid,
                                launched: false,
                                alreadyRunning: true,
                                windowCount: initialWins,
                                expectedBid: expectedBundleId,
                                observedBid: obsBid
                            )
                        }
                        let prep = hooks.prepareComposer(existing.pid, resolvedName, false)
                        cReady = prep.ready
                        cDet = prep.detail
                    }
                    // 若准备期间进程恰巧退出，转入未运行分支重新判定（绝不误报已运行就绪）
                    if hooks.isPidAlive(existing.pid) {
                        let actObs = hooks.readActivationObserved()
                        let curFront = hooks.frontmostSnapshot()
                        let stolen = actObs || (curFront.pid == existing.pid && frontBeforePid != existing.pid)
                        if strictNoFocus && stolen {
                            return LaunchAppResultDTO(
                                ok: false,
                                action: "launch-app",
                                app: resolvedName,
                                pid: existing.pid,
                                launched: false,
                                alreadyRunning: true,
                                windowCount: initialWins,
                                composerReady: false,
                                frontmostBefore: frontBeforeName,
                                frontmostAfter: curFront.name,
                                focusStolen: true,
                                activationObserved: actObs,
                                expectedBundleId: expectedBundleId,
                                observedBundleId: obsBid,
                                elapsedMs: elapsed(),
                                detail: "launch_focus_stolen_no_flash"
                            )
                        }
                        if !cReady, let reason = currentPreLaunchBlockReason() {
                            return abortedLaunchResult(
                                detail: reason,
                                resolvedApp: resolvedName,
                                pid: existing.pid,
                                launched: false,
                                alreadyRunning: true,
                                windowCount: initialWins,
                                expectedBid: expectedBundleId,
                                observedBid: obsBid,
                                focusStolen: stolen,
                                activationObserved: actObs
                            )
                        }
                        return LaunchAppResultDTO(
                            ok: needComposerWait ? cReady : true,
                            action: "launch-app",
                            app: resolvedName,
                            pid: existing.pid,
                            launched: false,
                            alreadyRunning: true,
                            windowCount: initialWins,
                            composerReady: cReady,
                            frontmostBefore: frontBeforeName,
                            frontmostAfter: curFront.name,
                            focusStolen: stolen,
                            activationObserved: actObs,
                            expectedBundleId: expectedBundleId,
                            observedBundleId: obsBid,
                            elapsedMs: elapsed(),
                            detail: cReady ? "already_running" : "already_running_composer_not_ready:\(cDet)"
                        )
                    }
                } else {
                    windowlessExisting = existing
                }
            }
        }

        // 2. 在调用 LaunchServices openApplication 之前核验目标 Bundle 存在性、真实 CFBundleIdentifier 与已知自激活风险
        let bundleInfo = hooks.inspectBundle()
        guard bundleInfo.found else {
            return LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: appName,
                pid: nil,
                launched: false,
                alreadyRunning: false,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: frontBeforeName,
                frontmostAfter: hooks.frontmostSnapshot().name,
                focusStolen: false,
                activationObserved: false,
                expectedBundleId: expectedBundleId,
                observedBundleId: "",
                elapsedMs: elapsed(),
                detail: "app_bundle_not_found"
            )
        }
        let effectiveExpectedBid = !expectedBundleId.isEmpty ? expectedBundleId : bundleInfo.observedBundleId
        // 同名假宿主拦截：磁盘上的 .app 包 CFBundleIdentifier 与预期不一致（或缺失）时，在实际拉起前直接拒绝
        if !expectedBundleId.isEmpty
            && (bundleInfo.observedBundleId.isEmpty
                || bundleInfo.observedBundleId.caseInsensitiveCompare(expectedBundleId) != .orderedSame) {
            return LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: appName,
                pid: nil,
                launched: false,
                alreadyRunning: false,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: frontBeforeName,
                frontmostAfter: hooks.frontmostSnapshot().name,
                focusStolen: false,
                activationObserved: false,
                expectedBundleId: expectedBundleId,
                observedBundleId: bundleInfo.observedBundleId,
                elapsedMs: elapsed(),
                detail: "bundle_mismatch"
            )
        }

        // 3. 严格禁切窗（strictNoFocus）且目标宿主存在不可靠阻止的冷启/无窗建窗自激活风险：在实际拉起前安全退避（0 启动、0 夺焦）
        if strictNoFocus && bundleInfo.hasPackagedSelfActivationRisk {
            let liveWindowless: LaunchRunningCandidate? = {
                if let cand = windowlessExisting, hooks.isPidAlive(cand.pid) {
                    return cand
                }
                return nil
            }()
            let riskDetail = (liveWindowless != nil)
                ? "preflight_windowless_reopen_focus_risk_no_flash"
                : "preflight_cold_start_focus_risk_no_flash"
            return LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: liveWindowless?.localizedName ?? appName,
                pid: liveWindowless?.pid,
                launched: false,
                alreadyRunning: liveWindowless != nil,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: frontBeforeName,
                frontmostAfter: hooks.frontmostSnapshot().name,
                focusStolen: false,
                activationObserved: false,
                expectedBundleId: effectiveExpectedBid,
                observedBundleId: bundleInfo.observedBundleId,
                elapsedMs: elapsed(),
                detail: riskDetail,
                guidance: bundleInfo.riskGuidance
            )
        }

        // 4. 发起受控启动前最后一次截止/取消复核（禁止过线后仍拉起进程）
        if let reason = currentPreLaunchBlockReason() {
            return abortedLaunchResult(
                detail: reason,
                resolvedApp: windowlessExisting?.localizedName ?? appName,
                pid: windowlessExisting?.pid,
                launched: false,
                alreadyRunning: windowlessExisting != nil,
                windowCount: 0,
                expectedBid: effectiveExpectedBid,
                observedBid: bundleInfo.observedBundleId
            )
        }
        // 若此前已有无窗进程，先绑定 trackedPid 防止 reopen 期间激活事件漏检
        let hadWindowlessBeforeOpen: Bool = {
            if let cand = windowlessExisting, hooks.isPidAlive(cand.pid) {
                hooks.setTrackedPid(cand.pid)
                return true
            }
            return false
        }()
        let spawn = hooks.openApplication()
        guard let targetPid = spawn.pid, targetPid > 0 else {
            let msg = spawn.errorMessage ?? "open_application_failed"
            let actObs = hooks.readActivationObserved()
            return LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: appName,
                pid: nil,
                launched: false,
                alreadyRunning: hadWindowlessBeforeOpen,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: frontBeforeName,
                frontmostAfter: hooks.frontmostSnapshot().name,
                focusStolen: actObs,
                activationObserved: actObs,
                expectedBundleId: effectiveExpectedBid,
                observedBundleId: spawn.bundleId,
                elapsedMs: elapsed(),
                detail: "launch_failed:\(msg)"
            )
        }

        hooks.setTrackedPid(targetPid)
        let obsBid = spawn.bundleId.isEmpty ? bundleInfo.observedBundleId : spawn.bundleId
        let resolvedName = spawn.localizedName.isEmpty ? appName : spawn.localizedName
        let didLaunchNew = !hadWindowlessBeforeOpen
        var focusStolen = hooks.readActivationObserved()

        if !effectiveExpectedBid.isEmpty && !obsBid.isEmpty
            && obsBid.caseInsensitiveCompare(effectiveExpectedBid) != .orderedSame {
            let actObs = hooks.readActivationObserved()
            return LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: resolvedName,
                pid: targetPid,
                launched: didLaunchNew,
                alreadyRunning: hadWindowlessBeforeOpen,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: frontBeforeName,
                frontmostAfter: hooks.frontmostSnapshot().name,
                focusStolen: focusStolen || actObs,
                activationObserved: actObs,
                expectedBundleId: effectiveExpectedBid,
                observedBundleId: obsBid,
                elapsedMs: elapsed(),
                detail: "bundle_mismatch"
            )
        }

        let maxWaitMs = Int(max(2.0, waitWindowSeconds) * 1000.0)
        var wcnt = 0
        var lastComposerDetail = "no_ax_windows"
        var sidebarSwitchAttempts = 0
        var hasUnhidden = !noActivate

        func sampleFocus() {
            if hooks.readActivationObserved() {
                focusStolen = true
            }
            let cur = hooks.frontmostSnapshot()
            if cur.pid == targetPid && frontBeforePid != targetPid {
                focusStolen = true
            }
        }

        func abortIfFocusStolenInStrictMode() -> LaunchAppResultDTO? {
            sampleFocus()
            let actObs = hooks.readActivationObserved()
            if strictNoFocus && (focusStolen || actObs) {
                return LaunchAppResultDTO(
                    ok: false,
                    action: "launch-app",
                    app: resolvedName,
                    pid: targetPid,
                    launched: didLaunchNew,
                    alreadyRunning: hadWindowlessBeforeOpen,
                    windowCount: wcnt,
                    composerReady: false,
                    frontmostBefore: frontBeforeName,
                    frontmostAfter: hooks.frontmostSnapshot().name,
                    focusStolen: true,
                    activationObserved: actObs,
                    expectedBundleId: effectiveExpectedBid,
                    observedBundleId: obsBid,
                    elapsedMs: elapsed(),
                    detail: "launch_focus_stolen_no_flash"
                )
            }
            return nil
        }

        func abortIfControlBlockedAfterSpawn() -> LaunchAppResultDTO? {
            if let aborted = abortIfFocusStolenInStrictMode() { return aborted }
            if let reason = currentPreLaunchBlockReason() {
                let actObs = hooks.readActivationObserved()
                return abortedLaunchResult(
                    detail: reason,
                    resolvedApp: resolvedName,
                    pid: targetPid,
                    launched: didLaunchNew,
                    alreadyRunning: hadWindowlessBeforeOpen,
                    windowCount: wcnt,
                    expectedBid: effectiveExpectedBid,
                    observedBid: obsBid,
                    focusStolen: focusStolen || actObs,
                    activationObserved: actObs
                )
            }
            return nil
        }

        if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
        while elapsed() < maxWaitMs {
            hooks.pollStep(0.02)
            if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
            wcnt = hooks.countWindows(targetPid)
            if wcnt > 0 {
                if !hasUnhidden && hooks.isPidHidden(targetPid) {
                    hooks.ensureAccessibility(targetPid)
                    if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
                    hooks.unhidePid(targetPid)
                    hasUnhidden = true
                    for _ in 0..<8 {
                        hooks.pollStep(0.02)
                        if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
                    }
                    wcnt = max(wcnt, hooks.countWindows(targetPid))
                }
                if !needComposerWait {
                    for _ in 0..<8 {
                        hooks.pollStep(0.05)
                        if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
                    }
                    let actObs = hooks.readActivationObserved()
                    return LaunchAppResultDTO(
                        ok: true,
                        action: "launch-app",
                        app: resolvedName,
                        pid: targetPid,
                        launched: didLaunchNew,
                        alreadyRunning: hadWindowlessBeforeOpen,
                        windowCount: wcnt,
                        composerReady: false,
                        frontmostBefore: frontBeforeName,
                        frontmostAfter: hooks.frontmostSnapshot().name,
                        focusStolen: focusStolen || actObs,
                        activationObserved: actObs,
                        expectedBundleId: effectiveExpectedBid,
                        observedBundleId: obsBid,
                        elapsedMs: elapsed(),
                        detail: "launched_window_ready"
                    )
                }
                if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
                let prep = hooks.prepareComposer(targetPid, resolvedName, false)
                if prep.switched {
                    sidebarSwitchAttempts += 1
                }
                lastComposerDetail = prep.detail
                if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
                if prep.ready {
                    for _ in 0..<6 {
                        hooks.pollStep(0.05)
                        if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
                    }
                    let actObs = hooks.readActivationObserved()
                    return LaunchAppResultDTO(
                        ok: true,
                        action: "launch-app",
                        app: resolvedName,
                        pid: targetPid,
                        launched: didLaunchNew,
                        alreadyRunning: hadWindowlessBeforeOpen,
                        windowCount: wcnt,
                        composerReady: true,
                        frontmostBefore: frontBeforeName,
                        frontmostAfter: hooks.frontmostSnapshot().name,
                        focusStolen: focusStolen || actObs,
                        activationObserved: actObs,
                        expectedBundleId: effectiveExpectedBid,
                        observedBundleId: obsBid,
                        elapsedMs: elapsed(),
                        detail: "launched_composer_ready"
                    )
                }
            }
            if !hooks.isPidAlive(targetPid) {
                break
            }
            hooks.pollStep(0.18)
            if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
        }

        sampleFocus()
        let actObs = hooks.readActivationObserved()
        if let aborted = abortIfControlBlockedAfterSpawn() { return aborted }
        let failDetail: String
        if !hooks.isPidAlive(targetPid) {
            failDetail = "launched_process_exited"
        } else if wcnt > 0 && needComposerWait {
            failDetail = "launch_composer_timeout:\(lastComposerDetail)"
        } else {
            failDetail = "launch_window_timeout"
        }
        return LaunchAppResultDTO(
            ok: false,
            action: "launch-app",
            app: resolvedName,
            pid: targetPid,
            launched: didLaunchNew,
            alreadyRunning: hadWindowlessBeforeOpen,
            windowCount: wcnt,
            composerReady: false,
            frontmostBefore: frontBeforeName,
            frontmostAfter: hooks.frontmostSnapshot().name,
            focusStolen: focusStolen || actObs,
            activationObserved: actObs,
            expectedBundleId: effectiveExpectedBid,
            observedBundleId: obsBid,
            elapsedMs: elapsed(),
            detail: failDetail
        )
    }

    // MARK: - 富文本输入框 AX 读回等价核验、长文分块节奏控制与未提交残文失败分类（纯 Foundation，供主程序与决策套件共用）

    enum ComposerReadbackEquivalence {
        enum AuthorizationTier: String, Equatable {
            /// 层 1：写中前缀等待显示差异（允许空段 NBSP、行内 NBSP、仅极首/极尾光标锚点、单尾合成 <br>、写中持续折叠 obs <= exp；严禁内部空行比预期多）
            case midWritePrefix = "mid_write_prefix"
            /// 层 2：真实提交授权（Return / AXPress 前；内部空段折叠须有写中持续折叠实证且从未先展开后缩减，绝不吞预期尾换行、绝不剥行内零宽字符）
            case submitAuthorization = "submit_authorization"
            /// 层 3：noSubmit 选中删除清理授权（Cmd+A + Delete 前；绝不使用宽松等价或允许空段折叠，要求严格无损一致 + 零漂移）
            case strictCleanup = "strict_cleanup"
        }

        struct RichTextAXNode {
            let role: String
            let value: String?
            let title: String?
            let children: [RichTextAXNode]

            init(role: String, value: String? = nil, title: String? = nil, children: [RichTextAXNode] = []) {
                self.role = role
                self.value = value
                self.title = title
                self.children = children
            }
        }

        struct WriteReadbackEvidence: Equatable {
            var chunkedRichTextWrite: Bool = false
            var isRichTextComposer: Bool = false
            var maxObservedNewlinesBySlot: [Int: Int] = [:]
            var firstObservedStepBySlot: [Int: Int] = [:]
            var confirmedCollapsedSlots: [Int: Int] = [:]
            var sawNewlineShrinkage: Bool = false
            var sawNewlineExpansionBeyondExpected: Bool = false
            var sawWriteTimeSyntheticTrailingBreak: Bool = false
            var sawWriteTimeNoSyntheticTrailingBreak: Bool = false
            var sawWriteTimeEdgeCursorAnchor: Bool = false
            var nonEmptyWriteReads: Int = 0

            static let none = WriteReadbackEvidence()

            var hasConsistentWriteTimeTrailingBreak: Bool {
                chunkedRichTextWrite && sawWriteTimeSyntheticTrailingBreak && !sawWriteTimeNoSyntheticTrailingBreak
            }

            func canAuthorizeCollapsedSlot(_ slotIndex: Int, expectedCount: Int, observedCount: Int) -> Bool {
                guard chunkedRichTextWrite,
                      !sawNewlineShrinkage,
                      !sawNewlineExpansionBeyondExpected,
                      expectedCount >= 2,
                      observedCount >= 1,
                      observedCount < expectedCount else {
                    return false
                }
                guard let confirmedObs = confirmedCollapsedSlots[slotIndex],
                      confirmedObs == observedCount else {
                    return false
                }
                let maxSeen = maxObservedNewlinesBySlot[slotIndex] ?? 0
                return maxSeen <= observedCount
            }
        }

        private enum Segment: Equatable {
            case text(String)
            case newlines(Int)
        }

        struct PrefixMatchResult: Equatable {
            let matched: Bool
            let matchedContentUTF8Bytes: Int
            let exactRawUTF8: Bool
            let usedRichTextEquivalence: Bool
            let mismatchReason: String?
        }

        struct FullMatchResult: Equatable {
            let matched: Bool
            let exactRawUTF8: Bool
            let usedRichTextEquivalence: Bool
            let mismatchReason: String?
        }

        static func normalizeLineEndings(_ text: String) -> String {
            text.replacingOccurrences(of: "\r\n", with: "\n")
                .replacingOccurrences(of: "\r", with: "\n")
        }

        private static func isCursorAnchorScalar(_ scalar: UnicodeScalar) -> Bool {
            scalar.value == 0x200B || scalar.value == 0xFEFF || scalar.value == 0x2060
        }

        /// 仅剥离文档极首与极尾的编辑器光标零宽锚点（U+200B / U+FEFF / U+2060）；
        /// 严禁剥离正文中间/行内或内部换行前后的零宽字符，亦绝不移除 U+200D（ZWJ 表情连接符）。
        static func stripDocumentEdgeCursorAnchors(_ text: String) -> (stripped: String, hadEdgeAnchor: Bool) {
            let scalars = Array(text.unicodeScalars)
            var start = 0
            var end = scalars.count
            while start < end && isCursorAnchorScalar(scalars[start]) {
                start += 1
            }
            while end > start && isCursorAnchorScalar(scalars[end - 1]) {
                end -= 1
            }
            let hadEdge = (start > 0 || end < scalars.count)
            guard hadEdge else { return (text, false) }
            var out = String.UnicodeScalarView()
            out.reserveCapacity(end - start)
            for i in start..<end {
                out.append(scalars[i])
            }
            return (String(out), true)
        }

        /// 仅在富文本编辑器模式做最小等价归一化（作用于观测文本 observed）：
        /// - 统一 CRLF/CR 为 LF；
        /// - 仅剥离文档极首与极尾的编辑器光标占位零宽字符（U+200B / U+FEFF / U+2060），绝不剥离行内零宽字符或 U+200D；
        /// - 将正文行内 NBSP (U+00A0) 1:1 映射为普通空格 (U+0020)，精确保留空格个数；
        /// - 当 collapseSingleNbspBlankLines=true 且文本多行时，仅将独占整行的单个 NBSP (`"\u{00A0}"`) 还原为空行 `""`（保留真实 ASCII 空格 0x20）。
        static func canonicalizeForComparison(
            _ text: String,
            richText: Bool,
            collapseSingleNbspBlankLines: Bool = true
        ) -> String {
            let lf = normalizeLineEndings(text)
            guard richText else { return lf }
            let edge = stripDocumentEdgeCursorAnchors(lf).stripped
            let lines = edge.components(separatedBy: "\n")
            let normalizedLines = lines.map { line -> String in
                if collapseSingleNbspBlankLines && lines.count > 1 && line == "\u{00A0}" {
                    return ""
                }
                var out = String.UnicodeScalarView()
                out.reserveCapacity(line.unicodeScalars.count)
                for scalar in line.unicodeScalars {
                    if scalar.value == 0x00A0 {
                        out.append(UnicodeScalar(0x0020)!)
                    } else {
                        out.append(scalar)
                    }
                }
                return String(out)
            }
            return normalizedLines.joined(separator: "\n")
        }

        static func matchesExactRawSnapshot(liveRaw: String, settledRawSnapshot: String) -> Bool {
            normalizeLineEndings(liveRaw).utf8.elementsEqual(normalizeLineEndings(settledRawSnapshot).utf8)
        }

        private static func tokenize(_ text: String) -> [Segment] {
            guard !text.isEmpty else { return [] }
            var segs: [Segment] = []
            var curText = ""
            var nlCount = 0

            func flushText() {
                if !curText.isEmpty {
                    segs.append(.text(curText))
                    curText = ""
                }
            }
            func flushNewlines() {
                if nlCount > 0 {
                    segs.append(.newlines(nlCount))
                    nlCount = 0
                }
            }

            for scalar in text.unicodeScalars {
                if scalar.value == 0x0A {
                    flushText()
                    nlCount += 1
                } else {
                    flushNewlines()
                    curText.unicodeScalars.append(scalar)
                }
            }
            flushText()
            flushNewlines()
            return segs
        }

        /// 计算有效内容进度字节数（每段非换行文本计实际 UTF-8 字节数，每组换行统一计 1 逻辑字节），
        /// 使单调进度不受 `\n\n -> \n` 折叠或 `U+00A0 -> 0x20` 字节长度回缩影响。
        static func contentUTF8ByteCount(_ text: String, richText: Bool) -> Int {
            let canon = canonicalizeForComparison(text, richText: richText)
            if !richText {
                return canon.utf8.count
            }
            var total = 0
            for seg in tokenize(canon) {
                switch seg {
                case .text(let t): total += t.utf8.count
                case .newlines: total += 1
                }
            }
            return total
        }

        private static func stripOneTrailingSyntheticBreak(_ edgeStripped: String) -> String? {
            guard edgeStripped.hasSuffix("\n") else { return nil }
            let trimmed = String(edgeStripped.dropLast())
            return stripDocumentEdgeCursorAnchors(trimmed).stripped
        }

        private static func recordNewlineObservations(
            preSegs: [Segment],
            obsSegs: [Segment],
            stepIndex: Int,
            allowNewCollapseConfirmation: Bool,
            evidence: inout WriteReadbackEvidence
        ) {
            for idx in 0..<obsSegs.count {
                guard idx < preSegs.count,
                      case .newlines(let pk) = preSegs[idx],
                      case .newlines(let om) = obsSegs[idx] else {
                    continue
                }
                let prevMax = evidence.maxObservedNewlinesBySlot[idx] ?? 0
                if om < prevMax {
                    evidence.sawNewlineShrinkage = true
                    evidence.confirmedCollapsedSlots.removeValue(forKey: idx)
                    continue
                }
                if om > prevMax {
                    evidence.maxObservedNewlinesBySlot[idx] = om
                    if evidence.firstObservedStepBySlot[idx] == nil {
                        evidence.firstObservedStepBySlot[idx] = stepIndex
                    }
                }
                if om == pk {
                    evidence.confirmedCollapsedSlots.removeValue(forKey: idx)
                } else if allowNewCollapseConfirmation && pk >= 2 && om >= 1 && om < pk {
                    let maxNow = evidence.maxObservedNewlinesBySlot[idx] ?? om
                    if maxNow == om {
                        let hasFollowingText = (idx < obsSegs.count - 1)
                        let firstStep = evidence.firstObservedStepBySlot[idx] ?? stepIndex
                        let persistentAcrossSteps = (prevMax == om && stepIndex > firstStep)
                        if hasFollowingText || persistentAcrossSteps {
                            evidence.confirmedCollapsedSlots[idx] = om
                        }
                    }
                }
            }
        }

        private static func alignPrefixSegments(
            _ preSegs: [Segment],
            _ obsSegs: [Segment],
            evidence: WriteReadbackEvidence,
            allowUnconfirmedCollapse: Bool
        ) -> (matched: Bool, matchedBytes: Int, reason: String?) {
            guard !obsSegs.isEmpty else { return (true, 0, nil) }
            guard obsSegs.count <= preSegs.count else {
                return (false, 0, "observed_exceeds_prefix_segments")
            }
            var matchedBytes = 0
            for idx in 0..<obsSegs.count {
                let isLast = (idx == obsSegs.count - 1)
                switch (preSegs[idx], obsSegs[idx]) {
                case (.text(let pt), .text(let ot)):
                    if isLast {
                        guard pt.utf8.starts(with: ot.utf8) else {
                            return (false, matchedBytes, "tail_segment_mismatch")
                        }
                        matchedBytes += ot.utf8.count
                    } else {
                        guard pt.utf8.elementsEqual(ot.utf8) else {
                            return (false, matchedBytes, "segment_mismatch_at_\(idx)")
                        }
                        matchedBytes += ot.utf8.count
                    }
                case (.newlines(let pk), .newlines(let om)):
                    if om > pk {
                        return (false, matchedBytes, "newline_run_exceeded_expected")
                    }
                    let prevMax = evidence.maxObservedNewlinesBySlot[idx] ?? 0
                    if om < prevMax {
                        return (false, matchedBytes, "newline_slot_shrunk_after_expansion")
                    }
                    if om < pk && !allowUnconfirmedCollapse {
                        let isInternalCollapsedWithFollowingText = !isLast
                        if isInternalCollapsedWithFollowingText && !evidence.canAuthorizeCollapsedSlot(idx, expectedCount: pk, observedCount: om) {
                            return (false, matchedBytes, "unverified_newline_collapse")
                        }
                        if isLast && !evidence.chunkedRichTextWrite && !evidence.canAuthorizeCollapsedSlot(idx, expectedCount: pk, observedCount: om) {
                            return (false, matchedBytes, "unverified_newline_collapse")
                        }
                    }
                    matchedBytes += 1
                default:
                    return (false, matchedBytes, "segment_kind_mismatch_at_\(idx)")
                }
            }
            return (true, matchedBytes, nil)
        }

        /// 层 1 前缀等价核验（无状态兼容入口）
        static func matchPrefix(expectedPrefix: String, observed: String, richText: Bool) -> PrefixMatchResult {
            var localEvidence = WriteReadbackEvidence(chunkedRichTextWrite: richText, isRichTextComposer: richText)
            return matchPrefix(
                expectedPrefix: expectedPrefix,
                observed: observed,
                richText: richText,
                stepIndex: 1,
                evidence: &localEvidence,
                allowNewCollapseConfirmation: true
            )
        }

        /// 层 1 前缀等价核验（带写中折叠/展开证据追踪）：
        /// - 非富文本：严格原始 UTF-8 前缀，零放宽；
        /// - 富文本：所有非换行文本段逐字节精确匹配，严禁内部换行多于预期（`observed > expected`），严禁行内零宽字符，
        ///   严禁先展开后缩减；仅容忍空段落/行内 NBSP、极首/极尾光标锚点、单尾合成 `<br>` 以及写中持续折叠 `1 <= observed <= expected`。
        static func matchPrefix(
            expectedPrefix: String,
            observed: String,
            richText: Bool,
            stepIndex: Int,
            evidence: inout WriteReadbackEvidence,
            allowNewCollapseConfirmation: Bool = true
        ) -> PrefixMatchResult {
            let normExp = normalizeLineEndings(expectedPrefix)
            let normObs = normalizeLineEndings(observed)
            if normObs.isEmpty {
                return PrefixMatchResult(matched: true, matchedContentUTF8Bytes: 0, exactRawUTF8: true, usedRichTextEquivalence: false, mismatchReason: nil)
            }

            let preSegs = tokenize(normExp)

            if richText && evidence.hasConsistentWriteTimeTrailingBreak && normObs.hasSuffix("\n") {
                let edge = stripDocumentEdgeCursorAnchors(normObs)
                if let withoutBreak = stripOneTrailingSyntheticBreak(edge.stripped) {
                    for collapseNbsp in [false, true] {
                        let canon = canonicalizeForComparison(withoutBreak, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                        let obsSegs = tokenize(canon)
                        let aligned = alignPrefixSegments(
                            preSegs,
                            obsSegs,
                            evidence: evidence,
                            allowUnconfirmedCollapse: allowNewCollapseConfirmation
                        )
                        if aligned.matched {
                            evidence.nonEmptyWriteReads += 1
                            if edge.hadEdgeAnchor { evidence.sawWriteTimeEdgeCursorAnchor = true }
                            evidence.sawWriteTimeSyntheticTrailingBreak = true
                            recordNewlineObservations(
                                preSegs: preSegs,
                                obsSegs: obsSegs,
                                stepIndex: stepIndex,
                                allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                                evidence: &evidence
                            )
                            return PrefixMatchResult(
                                matched: true,
                                matchedContentUTF8Bytes: aligned.matchedBytes,
                                exactRawUTF8: false,
                                usedRichTextEquivalence: true,
                                mismatchReason: nil
                            )
                        }
                    }
                }
            }

            if normExp.utf8.starts(with: normObs.utf8) {
                let obsSegs = tokenize(normObs)
                let aligned = alignPrefixSegments(
                    preSegs,
                    obsSegs,
                    evidence: evidence,
                    allowUnconfirmedCollapse: allowNewCollapseConfirmation
                )
                if aligned.matched {
                    evidence.nonEmptyWriteReads += 1
                    if !normExp.hasSuffix("\n") && !normObs.hasSuffix("\n") {
                        evidence.sawWriteTimeNoSyntheticTrailingBreak = true
                    }
                    recordNewlineObservations(
                        preSegs: preSegs,
                        obsSegs: obsSegs,
                        stepIndex: stepIndex,
                        allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                        evidence: &evidence
                    )
                    return PrefixMatchResult(
                        matched: true,
                        matchedContentUTF8Bytes: richText ? aligned.matchedBytes : normObs.utf8.count,
                        exactRawUTF8: true,
                        usedRichTextEquivalence: false,
                        mismatchReason: nil
                    )
                }
                return PrefixMatchResult(
                    matched: false,
                    matchedContentUTF8Bytes: aligned.matchedBytes,
                    exactRawUTF8: false,
                    usedRichTextEquivalence: false,
                    mismatchReason: aligned.reason
                )
            }

            guard richText else {
                return PrefixMatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: false, mismatchReason: "raw_utf8_prefix_mismatch")
            }

            let edge = stripDocumentEdgeCursorAnchors(normObs)
            if edge.stripped.isEmpty {
                evidence.sawWriteTimeEdgeCursorAnchor = true
                return PrefixMatchResult(matched: true, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: nil)
            }

            var lastReason = "rich_text_prefix_mismatch"
            var lastBytes = 0

            for collapseNbsp in [false, true] {
                let canon = canonicalizeForComparison(edge.stripped, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                let obsSegs = tokenize(canon)
                let aligned = alignPrefixSegments(
                    preSegs,
                    obsSegs,
                    evidence: evidence,
                    allowUnconfirmedCollapse: allowNewCollapseConfirmation
                )
                if aligned.matched {
                    evidence.nonEmptyWriteReads += 1
                    if edge.hadEdgeAnchor { evidence.sawWriteTimeEdgeCursorAnchor = true }
                    if !normExp.hasSuffix("\n") && !edge.stripped.hasSuffix("\n") {
                        evidence.sawWriteTimeNoSyntheticTrailingBreak = true
                    }
                    recordNewlineObservations(
                        preSegs: preSegs,
                        obsSegs: obsSegs,
                        stepIndex: stepIndex,
                        allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                        evidence: &evidence
                    )
                    return PrefixMatchResult(
                        matched: true,
                        matchedContentUTF8Bytes: aligned.matchedBytes,
                        exactRawUTF8: false,
                        usedRichTextEquivalence: true,
                        mismatchReason: nil
                    )
                }
                if let r = aligned.reason { lastReason = r }
                lastBytes = max(lastBytes, aligned.matchedBytes)
            }

            let endsWithSingleNewline = edge.stripped.hasSuffix("\n") && !edge.stripped.hasSuffix("\n\n")
            let endsWithAnchorThenNewline: Bool = {
                guard endsWithSingleNewline else { return false }
                let beforeNl = String(edge.stripped.dropLast())
                guard let lastScalar = beforeNl.unicodeScalars.last else { return false }
                return isCursorAnchorScalar(lastScalar)
            }()
            if endsWithSingleNewline, let withoutBreak = stripOneTrailingSyntheticBreak(edge.stripped) {
                let allowWithoutLagCheck = !normExp.hasSuffix("\n")
                    || edge.stripped.hasSuffix("\u{00A0}\n")
                    || endsWithAnchorThenNewline
                for collapseNbsp in [false, true] {
                    let canon = canonicalizeForComparison(withoutBreak, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                    let obsSegs = tokenize(canon)
                    if !allowWithoutLagCheck && !(obsSegs.count < preSegs.count) {
                        continue
                    }
                    let aligned = alignPrefixSegments(
                        preSegs,
                        obsSegs,
                        evidence: evidence,
                        allowUnconfirmedCollapse: allowNewCollapseConfirmation
                    )
                    if aligned.matched {
                        evidence.nonEmptyWriteReads += 1
                        if edge.hadEdgeAnchor { evidence.sawWriteTimeEdgeCursorAnchor = true }
                        evidence.sawWriteTimeSyntheticTrailingBreak = true
                        recordNewlineObservations(
                            preSegs: preSegs,
                            obsSegs: obsSegs,
                            stepIndex: stepIndex,
                            allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                            evidence: &evidence
                        )
                        return PrefixMatchResult(
                            matched: true,
                            matchedContentUTF8Bytes: aligned.matchedBytes,
                            exactRawUTF8: false,
                            usedRichTextEquivalence: true,
                            mismatchReason: nil
                        )
                    }
                    if let r = aligned.reason { lastReason = r }
                    lastBytes = max(lastBytes, aligned.matchedBytes)
                }
            }

            return PrefixMatchResult(
                matched: false,
                matchedContentUTF8Bytes: lastBytes,
                exactRawUTF8: false,
                usedRichTextEquivalence: true,
                mismatchReason: lastReason
            )
        }

        /// 层 2（提交授权）与层 3（noSubmit 严格无损清理授权）终态全文核验：
        /// - 非富文本：严格原始 UTF-8 逐字节相等；
        /// - 富文本：严禁多添空行、严禁行内 U+200B/U+FEFF/U+2060、严禁吞掉预期尾换行；
        ///   层 2 下内部空段折叠（`observed < expected`）必须具备 `evidence.canAuthorizeCollapsedSlot` 实证；
        ///   层 3（`.strictCleanup`）绝对禁止任何空段折叠或宽松等价。
        static func matchFull(
            expected: String,
            observed: String,
            richText: Bool,
            tier: AuthorizationTier = .submitAuthorization,
            evidence: WriteReadbackEvidence = .none
        ) -> FullMatchResult {
            let normExp = normalizeLineEndings(expected)
            let normObs = normalizeLineEndings(observed)
            if normExp.utf8.elementsEqual(normObs.utf8) {
                if evidence.sawNewlineShrinkage || evidence.sawNewlineExpansionBeyondExpected {
                    return FullMatchResult(
                        matched: false,
                        exactRawUTF8: false,
                        usedRichTextEquivalence: false,
                        mismatchReason: evidence.sawNewlineShrinkage ? "newline_slot_shrunk_after_expansion" : "newline_run_exceeded_expected"
                    )
                }
                return FullMatchResult(matched: true, exactRawUTF8: true, usedRichTextEquivalence: false, mismatchReason: nil)
            }
            guard richText else {
                return FullMatchResult(matched: false, exactRawUTF8: false, usedRichTextEquivalence: false, mismatchReason: "raw_utf8_mismatch")
            }
            if tier == .strictCleanup {
                guard evidence.chunkedRichTextWrite && evidence.isRichTextComposer else {
                    return FullMatchResult(matched: false, exactRawUTF8: false, usedRichTextEquivalence: false, mismatchReason: "strict_cleanup_requires_exact_utf8")
                }
            }
            if evidence.sawNewlineShrinkage {
                return FullMatchResult(matched: false, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: "newline_slot_shrunk_after_expansion")
            }
            if evidence.sawNewlineExpansionBeyondExpected {
                return FullMatchResult(matched: false, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: "newline_run_exceeded_expected")
            }

            let expSegs = tokenize(normExp)
            let edge = stripDocumentEdgeCursorAnchors(normObs)
            if tier == .strictCleanup && edge.hadEdgeAnchor && evidence.nonEmptyWriteReads > 0 && !evidence.sawWriteTimeEdgeCursorAnchor {
                return FullMatchResult(matched: false, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: "unexpected_edge_cursor_anchor_in_cleanup")
            }

            func compareFullSegs(_ obsSegs: [Segment]) -> (matched: Bool, reason: String?) {
                guard expSegs.count == obsSegs.count else {
                    if let lastExp = expSegs.last, case .newlines = lastExp,
                       let lastObs = obsSegs.last, case .text = lastObs {
                        return (false, "trailing_newline_missing")
                    }
                    return (false, "segment_count_mismatch")
                }
                for idx in 0..<expSegs.count {
                    let isTrailing = (idx == expSegs.count - 1)
                    let isLeading = (idx == 0)
                    switch (expSegs[idx], obsSegs[idx]) {
                    case (.text(let et), .text(let ot)):
                        guard et.utf8.elementsEqual(ot.utf8) else {
                            return (false, "text_segment_mismatch_at_\(idx)")
                        }
                    case (.newlines(let ek), .newlines(let om)):
                        if om > ek {
                            return (false, "newline_run_exceeded_expected")
                        }
                        if om == ek {
                            continue
                        }
                        if isTrailing || isLeading {
                            return (false, "trailing_newline_missing")
                        }
                        if tier == .strictCleanup {
                            return (false, "strict_cleanup_forbids_newline_collapse")
                        }
                        guard evidence.canAuthorizeCollapsedSlot(idx, expectedCount: ek, observedCount: om) else {
                            return (false, "unverified_newline_collapse")
                        }
                    default:
                        return (false, "segment_kind_mismatch_at_\(idx)")
                    }
                }
                return (true, nil)
            }

            var lastReason = "rich_text_full_mismatch"
            for collapseNbsp in [false, true] {
                let canon = canonicalizeForComparison(edge.stripped, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                let res = compareFullSegs(tokenize(canon))
                if res.matched {
                    return FullMatchResult(matched: true, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: nil)
                }
                if let r = res.reason { lastReason = r }
            }

            let expEndsWithNewline = normExp.hasSuffix("\n")
            let allowSingleTrailingBreak: Bool = {
                if !expEndsWithNewline && edge.stripped.hasSuffix("\n") && !edge.stripped.hasSuffix("\n\n") {
                    if tier == .strictCleanup {
                        return evidence.hasConsistentWriteTimeTrailingBreak
                    }
                    return true
                }
                if expEndsWithNewline && edge.stripped.hasSuffix("\u{00A0}\n") {
                    if tier == .strictCleanup {
                        return evidence.hasConsistentWriteTimeTrailingBreak
                    }
                    return true
                }
                return false
            }()

            if allowSingleTrailingBreak, let withoutBreak = stripOneTrailingSyntheticBreak(edge.stripped) {
                for collapseNbsp in [false, true] {
                    let canon = canonicalizeForComparison(withoutBreak, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                    let res = compareFullSegs(tokenize(canon))
                    if res.matched {
                        return FullMatchResult(matched: true, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: nil)
                    }
                    if let r = res.reason { lastReason = r }
                }
            }

            return FullMatchResult(matched: false, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: lastReason)
        }

        private static let paragraphContainerRoles: Set<String> = [
            "AXGroup", "AXParagraph", "AXListItem", "AXHeading", "AXBlockquote", "AXCodeBlock",
        ]

        private static func collectInlineText(
            _ node: RichTextAXNode,
            depth: Int,
            visited: inout Int,
            normalizeLineEndings shouldNormalize: Bool = true
        ) -> String {
            guard depth <= 12, visited < 800 else { return "" }
            visited += 1
            if node.role == "AXStaticText" || node.role == "AXTextArea" || node.role == "AXTextField" {
                if let v = node.value, !v.isEmpty {
                    return shouldNormalize ? normalizeLineEndings(v) : v
                }
                if let t = node.title, !t.isEmpty {
                    return shouldNormalize ? normalizeLineEndings(t) : t
                }
                return ""
            }
            if node.children.isEmpty {
                return ""
            }
            var pieces: [String] = []
            for c in node.children {
                let s = collectInlineText(c, depth: depth + 1, visited: &visited, normalizeLineEndings: shouldNormalize)
                if !s.isEmpty {
                    pieces.append(s)
                }
            }
            return pieces.joined()
        }

        private static func containsBlockChild(_ node: RichTextAXNode) -> Bool {
            node.children.contains { c in
                paragraphContainerRoles.contains(c.role) || c.role == "AXList"
            }
        }

        /// 结构化段落树原始段落提取（完整保留首部、中间与尾部空段落，绝不吞掉纯空格/Tab 草稿行）
        static func extractRawParagraphs(
            _ root: RichTextAXNode,
            normalizeLineEndings shouldNormalize: Bool = true
        ) -> (hasStructure: Bool, paragraphs: [String]) {
            var paragraphs: [String] = []
            var hasStructure = false
            var visited = 0

            func collectBlocks(_ node: RichTextAXNode, depth: Int) {
                guard depth <= 12, visited < 800 else { return }
                visited += 1
                for child in node.children {
                    if child.role == "AXStaticText" || child.role == "AXTextArea" || child.role == "AXTextField" {
                        hasStructure = true
                        let inline = collectInlineText(child, depth: depth + 1, visited: &visited, normalizeLineEndings: shouldNormalize)
                        if !inline.isEmpty {
                            paragraphs.append(inline)
                        }
                    } else if child.role == "AXList" {
                        hasStructure = true
                        collectBlocks(child, depth: depth + 1)
                    } else if paragraphContainerRoles.contains(child.role) {
                        hasStructure = true
                        if containsBlockChild(child) {
                            collectBlocks(child, depth: depth + 1)
                        } else {
                            let inline = collectInlineText(child, depth: depth + 1, visited: &visited, normalizeLineEndings: shouldNormalize)
                            if inline == "\n" {
                                // `<p><br></p>` 空段落占位
                                paragraphs.append("")
                            } else {
                                paragraphs.append(inline)
                            }
                        }
                    } else {
                        collectBlocks(child, depth: depth + 1)
                    }
                }
            }

            collectBlocks(root, depth: 0)
            return (hasStructure, paragraphs)
        }

        /// 段落感知的富文本 AX 子树正文重组器（仅用于顶层 AXValue 为空/占位的独立回退路径）：
        /// - 同段落内多个内联 AXStaticText 直接拼接（不误插 "\n"）；
        /// - 段落级容器（AXGroup/AXParagraph/AXListItem）之间按 "\n" 拼接，并保留夹在非空段之间的空段落（还原 "\n\n"）；
        /// - 纯空格草稿保留不丢弃，仅去除空白编辑器占位（如单个空 `<p><br></p>`）。
        static func reconstructParagraphTreeText(_ root: RichTextAXNode) -> String {
            var (_, paragraphs) = extractRawParagraphs(root)
            // 仅去除尾部合成空段落，保留中间空段落以还原 `\n\n`；若全部为空返回 ""
            while let last = paragraphs.last, last.isEmpty {
                paragraphs.removeLast()
            }
            guard !paragraphs.isEmpty else { return "" }
            let joined = paragraphs.joined(separator: "\n")
            if joined == "\n" {
                return ""
            }
            return normalizeLineEndings(joined)
        }

        enum ProjectionMergeResult: Equatable {
            case resolved(String)
            case unreadable
            case contradiction(String)

            var resolvedText: String? {
                if case .resolved(let s) = self { return s }
                return nil
            }
        }

        struct ParsedLineProjection: Equatable {
            let leadingNewlines: Int
            let blocks: [String]
            let internalGaps: [Int]
            let trailingNewlines: Int

            func render() -> String {
                guard !blocks.isEmpty else {
                    return String(repeating: "\n", count: leadingNewlines + trailingNewlines)
                }
                var out = String(repeating: "\n", count: leadingNewlines)
                for i in 0..<blocks.count {
                    if i > 0 {
                        out += String(repeating: "\n", count: internalGaps[i - 1])
                    }
                    out += blocks[i]
                }
                out += String(repeating: "\n", count: trailingNewlines)
                return out
            }
        }

        static func parseLinesProjection(_ lines: [String]) -> ParsedLineProjection {
            guard !lines.isEmpty else {
                return ParsedLineProjection(leadingNewlines: 0, blocks: [], internalGaps: [], trailingNewlines: 0)
            }
            guard let firstIdx = lines.firstIndex(where: { !$0.isEmpty }),
                  let lastIdx = lines.lastIndex(where: { !$0.isEmpty }) else {
                return ParsedLineProjection(
                    leadingNewlines: max(0, lines.count - 1),
                    blocks: [],
                    internalGaps: [],
                    trailingNewlines: 0
                )
            }
            let leading = firstIdx
            let trailing = (lines.count - 1) - lastIdx
            var blocks: [String] = []
            var gaps: [Int] = []
            var emptyRun = 0
            for idx in firstIdx...lastIdx {
                let line = lines[idx]
                if line.isEmpty {
                    emptyRun += 1
                } else {
                    if !blocks.isEmpty {
                        gaps.append(1 + emptyRun)
                    }
                    blocks.append(line)
                    emptyRun = 0
                }
            }
            return ParsedLineProjection(
                leadingNewlines: leading,
                blocks: blocks,
                internalGaps: gaps,
                trailingNewlines: trailing
            )
        }

        static func parseTextProjection(_ raw: String, normalizeLineEndings shouldNormalize: Bool = true) -> ParsedLineProjection {
            let text = shouldNormalize ? normalizeLineEndings(raw) : raw
            if text.isEmpty {
                return ParsedLineProjection(leadingNewlines: 0, blocks: [], internalGaps: [], trailingNewlines: 0)
            }
            return parseLinesProjection(text.components(separatedBy: "\n"))
        }

        /// macOS Chromium 把非空段落开头的 ASCII 空格放到上一个段落的换行前。
        /// 仅在后台提交本次已写文本时校验这个投影。不得从 AXValue 反推正文：
        /// "A \n  B" 和 "A\n   B" 可投影成同一个字符串，必须另有逐字节匹配的段落树。
        private static func matchesIndentedProjection(
            top: String, root: RichTextAXNode, paragraphs: [String], expectedWrite: String
        ) -> Bool {
            guard root.role == "AXTextArea", paragraphs.count >= 2,
                  root.children.count == paragraphs.count,
                  paragraphs.joined(separator: "\n").utf8.elementsEqual(expectedWrite.utf8) else { return false }

            var projected = ""
            var movedIndent = false
            for (i, line) in paragraphs.enumerated() {
                let group = root.children[i]
                // 只接纳实测的扁平段落结构。拒绝未知子节点、部分可读的树和混合块。
                guard group.role == "AXGroup",
                      group.children.allSatisfy({ $0.role == "AXStaticText" && $0.value != nil }),
                      group.children.compactMap(\.value).joined().utf8.elementsEqual(line.utf8),
                      !line.contains("\n"), !line.contains("\r") else { return false }
                if i == 0 {
                    projected = line
                    continue
                }
                let spaces = line.prefix { $0 == " " }
                if !line.isEmpty && spaces.count == line.count { return false }
                if !spaces.isEmpty && !paragraphs[i - 1].isEmpty {
                    projected += spaces + "\n" + line.dropFirst(spaces.count)
                    movedIndent = true
                } else if !line.isEmpty && i >= 2 && paragraphs[i - 1].isEmpty && !paragraphs[i - 2].isEmpty {
                    // 仅折叠夹在两个正文段之间的单个空段，保留首尾、连续空段和所有缩进。
                    projected += line
                } else {
                    projected += "\n" + line
                }
            }
            return movedIndent && projected.utf8.elementsEqual(top.utf8)
        }

        /// 逐分隔位置严格校验顶层 AXValue 与子节点段落树（绝不按非空行与总换行数猜测，绝不吞空白，矛盾结构一律拒绝）：
        /// 1. 全部非空段（含纯空格/Tab 空白行）必须 1:1 按 UTF-8 逐字节完全一致；
        /// 2. 前导空行必须精确一致（树少于或多于顶层一律判矛盾）；
        /// 3. 每一处内部间隔 i 独立核验：仅允许完全一致（top_i == tree_i）或已验证的 Chromium AX 空段折叠（top_i == 1 且 tree_i >= 2）；
        ///    如顶层 "A\n\nB\nC" 与树 "A\nB\n\n\nC" 在第 0 处出现 top=2 > tree=1，立即判 contradiction 拒绝提交与清理；
        /// 4. 尾部空行仅允许完全一致（top == tree）或 Chromium 尾部折叠（top == 1 且 tree >= 2），top=0/tree>=1 或 top>=1/tree=0 一律判矛盾。
        static func resolveTopAndParagraphTree(
            topRaw: String?,
            root: RichTextAXNode,
            normalizeLineEndings shouldNormalize: Bool = true,
            expectedWrite: String? = nil
        ) -> ProjectionMergeResult {
            let normTop = topRaw.map { shouldNormalize ? normalizeLineEndings($0) : $0 }
            let (hasStructure, rawParagraphs) = extractRawParagraphs(root, normalizeLineEndings: shouldNormalize)

            // 顶层为空 / 仅单个 Lexical 换行占位 "\n" / 不可读时，沿用段落树独立读回路径
            let isTopEmptyOrSentinel: Bool = {
                guard let t = normTop else { return true }
                return t.isEmpty || t == "\n"
            }()

            if !isTopEmptyOrSentinel, let top = normTop {
                guard hasStructure else {
                    return .resolved(top)
                }
                let tProj = parseTextProjection(top, normalizeLineEndings: shouldNormalize)
                let treeFlatLines = rawParagraphs.flatMap { $0.components(separatedBy: "\n") }
                let rProj = parseLinesProjection(treeFlatLines)

                guard tProj.blocks.count == rProj.blocks.count,
                      zip(tProj.blocks, rProj.blocks).allSatisfy({ $0.utf8.elementsEqual($1.utf8) }) else {
                    if shouldNormalize, let expectedWrite, let topRaw,
                       matchesIndentedProjection(top: topRaw, root: root, paragraphs: rawParagraphs, expectedWrite: expectedWrite) {
                        return .resolved(rawParagraphs.joined(separator: "\n"))
                    }
                    return .contradiction("projection_blocks_mismatch")
                }
                guard tProj.leadingNewlines == rProj.leadingNewlines else {
                    return .contradiction("leading_blank_line_contradiction:top=\(tProj.leadingNewlines),tree=\(rProj.leadingNewlines)")
                }

                var mergedGaps: [Int] = []
                mergedGaps.reserveCapacity(tProj.internalGaps.count)
                for idx in 0..<tProj.internalGaps.count {
                    let tg = tProj.internalGaps[idx]
                    let rg = rProj.internalGaps[idx]
                    if tg == rg {
                        mergedGaps.append(tg)
                    } else if tg == 1 && rg >= 2 {
                        mergedGaps.append(rg)
                    } else {
                        return .contradiction("internal_gap_contradiction_at_\(idx):top=\(tg),tree=\(rg)")
                    }
                }

                let mergedTrailing: Int
                if tProj.trailingNewlines == rProj.trailingNewlines {
                    mergedTrailing = tProj.trailingNewlines
                } else if tProj.trailingNewlines == 1 && rProj.trailingNewlines >= 2 {
                    mergedTrailing = rProj.trailingNewlines
                } else {
                    return .contradiction("trailing_blank_line_contradiction:top=\(tProj.trailingNewlines),tree=\(rProj.trailingNewlines)")
                }

                let merged = ParsedLineProjection(
                    leadingNewlines: tProj.leadingNewlines,
                    blocks: tProj.blocks,
                    internalGaps: mergedGaps,
                    trailingNewlines: mergedTrailing
                )
                return .resolved(merged.render())
            }

            guard hasStructure else {
                return topRaw == nil ? .unreadable : .resolved("")
            }
            if shouldNormalize {
                let reconstructed = reconstructParagraphTreeText(root)
                if !reconstructed.isEmpty {
                    return .resolved(normalizeLineEndings(reconstructed))
                }
            } else {
                var trimmed = rawParagraphs
                while let last = trimmed.last, last.isEmpty {
                    trimmed.removeLast()
                }
                if !trimmed.isEmpty {
                    let joined = trimmed.joined(separator: "\n")
                    if joined != "\n" && !joined.isEmpty {
                        return .resolved(joined)
                    }
                }
            }
            return topRaw == nil ? .unreadable : .resolved("")
        }

        /// 兼容辅助入口：矛盾结构与不可读均返回 nil，绝不以任意单侧覆盖放行提交或删除。
        static func mergeTopValueWithStructuredParagraphTree(topRaw: String?, root: RichTextAXNode) -> String? {
            resolveTopAndParagraphTree(topRaw: topRaw, root: root).resolvedText
        }
    }

    // MARK: - 失败分类辅助（区分未提交残文只读核查、提交未知复核与写前可重试退避）

    enum ComposerFailureCategory: String, Equatable {
        case prewriteRetryable = "prewrite_retryable"
        case prewriteManual = "prewrite_manual"
        case unsubmittedResidueReadonly = "unsubmitted_residue_readonly"
        case submittedUnconfirmedReadonly = "submitted_unconfirmed_readonly"
    }

    static func classifyComposerResultDetail(_ detail: String) -> ComposerFailureCategory {
        let d = detail.trimmingCharacters(in: .whitespacesAndNewlines)
        if d == "chunk_overwrite_detected"
            || d == "text_truncated_or_mismatch"
            || d == "cleanup_aborted_content_changed"
            || d.hasPrefix("write_unverified_") {
            return .unsubmittedResidueReadonly
        }
        if d == "submit_unconfirmed"
            || d.hasPrefix("submit_unconfirmed_")
            || d == "bg_send_uncertain"
            || d == "bg_send_invalid_receipt"
            || d == "rpc_response_lost"
            || d == "rpc_write_partial" {
            return .submittedUnconfirmedReadonly
        }
        if d == "preflight_shared_editor_non_atomic_submit"
            || d.contains("focus_stolen")
            || d.contains("focus_risk")
            || d.contains("focus_unverified") {
            return .prewriteManual
        }
        return .prewriteRetryable
    }

    // MARK: - 生产分块键入与异步回读收敛引擎（支持 1000+ 字富文本长文、写中折叠实证、零漂移锁与真实覆盖精准区分）

    struct ChunkedWriteHooks {
        let preflight: () -> String?
        let contextIssueAfterWrite: () -> String?
        let isComposerFocused: () -> Bool
        let readText: (_ postedPrefix: String) -> String?
        let sendNewline: (@escaping () -> Bool) -> Bool
        let sendChunk: (String, @escaping () -> Bool) -> Bool
        let sleepUs: (UInt32) -> Void
    }

    struct ChunkedWriteOutcome: Equatable {
        let ok: Bool
        let detail: String?
        let sawText: Bool
        let prefixWrittenUTF16: Int
        let totalStepsPosted: Int
        let maxObservedContentBytes: Int
        let retryReadsCount: Int
        let backpressureWaitsCount: Int
        let usedRichTextEquivalence: Bool
        let beforeFirstWrite: Bool
        let evidence: ComposerReadbackEquivalence.WriteReadbackEvidence
    }

    struct SettleReadbackOutcome: Equatable {
        let value: String?
        let matched: Bool
        let sawNonEmpty: Bool
        let sawUnreadable: Bool
        let attemptsUsed: Int
        let usedRichTextEquivalence: Bool
        let settledRawSnapshot: String?
        let mismatchReason: String?
    }

    /// 按需自适应计算长文写后回读等待次数（短文保持快速，1000+ 字长文给予充分异步回显收敛窗口）
    static func recommendedSettleAttempts(expectedUTF16Count: Int, baseAttempts: Int, richText: Bool) -> Int {
        let base = max(1, baseAttempts)
        guard richText, expectedUTF16Count > 128 else { return base }
        return min(30, max(base, 8 + expectedUTF16Count / 64))
    }

    /// 富文本/纯文本写后异步回读收敛（严格区分层 2 提交授权与层 3 严格清理授权，并锁定 settledRawSnapshot）：
    /// - 命中对应授权层级的全文核验立即返回并固化 `settledRawSnapshot`；
    /// - 绝不在收敛轮询阶段伪造新的折叠证据（`allowNewCollapseConfirmation: false`）；
    /// - 发现不可读记录 `sawUnreadable` 绝不抹去；
    /// - 曾见非空后突然变空立刻返回供上层判 `write_unverified_state_lost`；
    /// - 发现非前缀异文、多添空行、行内零宽或先展开后缩减立即早停。
    static func settleRichTextReadback(
        expected: String,
        richText: Bool,
        maxAttempts: Int = 5,
        intervalUs: UInt32 = 60_000,
        authorizationTier: ComposerReadbackEquivalence.AuthorizationTier = .submitAuthorization,
        writeEvidence: ComposerReadbackEquivalence.WriteReadbackEvidence = .none,
        readText: () -> String?,
        contextIssue: () -> String? = { nil },
        sleepUs: (UInt32) -> Void = { usleep($0) }
    ) -> SettleReadbackOutcome {
        let normExpected = ComposerReadbackEquivalence.normalizeLineEndings(expected)
        let budget = recommendedSettleAttempts(
            expectedUTF16Count: normExpected.utf16.count,
            baseAttempts: maxAttempts,
            richText: richText
        )
        let maxStagnantReads = max(5, maxAttempts)
        var lastVal: String? = nil
        var sawNonEmpty = false
        var sawUnreadable = false
        var maxMatchedBytes = 0
        var stagnantCount = 0
        var usedEquiv = false
        var attemptsUsed = 0
        var liveEvidence = writeEvidence

        for attempt in 0..<budget {
            if attempt > 0 {
                sleepUs(intervalUs)
                if contextIssue() != nil {
                    return SettleReadbackOutcome(
                        value: lastVal,
                        matched: false,
                        sawNonEmpty: sawNonEmpty,
                        sawUnreadable: sawUnreadable,
                        attemptsUsed: attemptsUsed,
                        usedRichTextEquivalence: usedEquiv,
                        settledRawSnapshot: nil,
                        mismatchReason: "context_issue"
                    )
                }
            }
            attemptsUsed = attempt + 1
            let cur = readText().map { ComposerReadbackEquivalence.normalizeLineEndings($0) }
            if cur == nil {
                sawUnreadable = true
            } else if let c = cur {
                if c.isEmpty && sawNonEmpty {
                    return SettleReadbackOutcome(
                        value: c,
                        matched: false,
                        sawNonEmpty: true,
                        sawUnreadable: sawUnreadable,
                        attemptsUsed: attemptsUsed,
                        usedRichTextEquivalence: usedEquiv,
                        settledRawSnapshot: nil,
                        mismatchReason: "state_lost"
                    )
                }
                if !c.isEmpty {
                    sawNonEmpty = true
                    let full = ComposerReadbackEquivalence.matchFull(
                        expected: normExpected,
                        observed: c,
                        richText: richText,
                        tier: authorizationTier,
                        evidence: liveEvidence
                    )
                    if full.matched {
                        return SettleReadbackOutcome(
                            value: c,
                            matched: true,
                            sawNonEmpty: true,
                            sawUnreadable: sawUnreadable,
                            attemptsUsed: attemptsUsed,
                            usedRichTextEquivalence: usedEquiv || full.usedRichTextEquivalence,
                            settledRawSnapshot: c,
                            mismatchReason: nil
                        )
                    }
                    var probeEvidence = liveEvidence
                    let pref = ComposerReadbackEquivalence.matchPrefix(
                        expectedPrefix: normExpected,
                        observed: c,
                        richText: richText,
                        stepIndex: 100_000 + attempt,
                        evidence: &probeEvidence,
                        allowNewCollapseConfirmation: false
                    )
                    if pref.usedRichTextEquivalence {
                        usedEquiv = true
                    }
                    if !pref.matched || pref.matchedContentUTF8Bytes < maxMatchedBytes {
                        return SettleReadbackOutcome(
                            value: c,
                            matched: false,
                            sawNonEmpty: true,
                            sawUnreadable: sawUnreadable,
                            attemptsUsed: attemptsUsed,
                            usedRichTextEquivalence: usedEquiv,
                            settledRawSnapshot: nil,
                            mismatchReason: pref.mismatchReason ?? full.mismatchReason
                        )
                    }
                    liveEvidence.maxObservedNewlinesBySlot = probeEvidence.maxObservedNewlinesBySlot
                    if pref.matchedContentUTF8Bytes > maxMatchedBytes {
                        maxMatchedBytes = pref.matchedContentUTF8Bytes
                        stagnantCount = 0
                    } else {
                        stagnantCount += 1
                        if stagnantCount >= maxStagnantReads && attempt + 1 >= maxAttempts {
                            return SettleReadbackOutcome(
                                value: c,
                                matched: false,
                                sawNonEmpty: true,
                                sawUnreadable: sawUnreadable,
                                attemptsUsed: attemptsUsed,
                                usedRichTextEquivalence: usedEquiv,
                                settledRawSnapshot: nil,
                                mismatchReason: full.mismatchReason ?? "settle_stagnant"
                            )
                        }
                    }
                }
            }
            lastVal = cur
        }

        return SettleReadbackOutcome(
            value: lastVal,
            matched: false,
            sawNonEmpty: sawNonEmpty,
            sawUnreadable: sawUnreadable,
            attemptsUsed: attemptsUsed,
            usedRichTextEquivalence: usedEquiv,
            settledRawSnapshot: nil,
            mismatchReason: "settle_exhausted"
        )
    }

    /// 生产分块键入与逐块核验核心：
    /// 1) 保留全部写前/写中上下文门禁（会话、窗口、附件、焦点、目标前台 HID 活动）；
    /// 2) 使用层 1 `ComposerReadbackEquivalence.matchPrefix` 严拦多添空行、行内零宽与先展开后缩减，并逐槽位采集写中折叠实证 `WriteReadbackEvidence`；
    /// 3) 对富文本瞬态 DOM/AX 重排仅执行有界只读重读（绝不盲重敲、绝不盲删、不污染已提交证据）；
    /// 4) 当长文异步回显落后超过 96 字节时执行有界只读背压等待，防止 Electron/Chromium 键盘事件队列溢出。
    static func executeChunkedWriteAndVerify(
        expectedText: String,
        richText: Bool,
        isRichTextComposer: Bool? = nil,
        maxUTF16Units: Int = 16,
        hooks: ChunkedWriteHooks
    ) -> ChunkedWriteOutcome {
        let normExpected = ComposerReadbackEquivalence.normalizeLineEndings(expectedText)
        let steps = SkyLightDriver.buildTypingSteps(normExpected, maxUTF16Units: maxUTF16Units)
        var prefix = ""
        var maxObservedContentBytes = 0
        var totalStepsPosted = 0
        var retryReadsCount = 0
        var backpressureWaitsCount = 0
        var usedEquiv = false
        var evidence = ComposerReadbackEquivalence.WriteReadbackEvidence(
            chunkedRichTextWrite: richText,
            isRichTextComposer: isRichTextComposer ?? richText
        )

        func fail(_ detail: String?, beforeFirstWrite: Bool = false) -> ChunkedWriteOutcome {
            ChunkedWriteOutcome(
                ok: false,
                detail: detail,
                sawText: maxObservedContentBytes > 0,
                prefixWrittenUTF16: prefix.utf16.count,
                totalStepsPosted: totalStepsPosted,
                maxObservedContentBytes: maxObservedContentBytes,
                retryReadsCount: retryReadsCount,
                backpressureWaitsCount: backpressureWaitsCount,
                usedRichTextEquivalence: usedEquiv,
                beforeFirstWrite: beforeFirstWrite,
                evidence: evidence
            )
        }

        for chunk in steps {
            var blocked: String? = nil
            func authorizeChunk() -> Bool {
                if prefix.isEmpty {
                    blocked = hooks.preflight()
                    if blocked == nil && !hooks.isComposerFocused() {
                        blocked = "preflight_session_not_matched"
                    }
                } else {
                    blocked = hooks.contextIssueAfterWrite()
                }
                return blocked == nil
            }

            let posted: Bool
            if chunk == "\n" {
                posted = hooks.sendNewline(authorizeChunk)
            } else {
                posted = hooks.sendChunk(chunk, authorizeChunk)
            }
            if let issue = blocked {
                return fail(issue, beforeFirstWrite: prefix.isEmpty)
            }
            guard posted else {
                return fail(prefix.isEmpty ? nil : "write_unverified_partial", beforeFirstWrite: prefix.isEmpty)
            }

            prefix += chunk
            totalStepsPosted += 1
            if prefix.utf8.count == normExpected.utf8.count {
                break
            }

            guard var mid = hooks.readText(prefix).map({ ComposerReadbackEquivalence.normalizeLineEndings($0) }) else {
                return fail("write_unverified_unreadable")
            }

            if chunk != "\n", !mid.isEmpty, mid.utf8.elementsEqual(chunk.utf8), mid.utf8.count < prefix.utf8.count,
               !prefix.utf8.starts(with: mid.utf8) {
                hooks.sleepUs(20_000)
                retryReadsCount += 1
                if let issue = hooks.contextIssueAfterWrite() {
                    return fail(issue)
                }
                guard let reread = hooks.readText(prefix).map({ ComposerReadbackEquivalence.normalizeLineEndings($0) }) else {
                    return fail("write_unverified_unreadable")
                }
                if reread.utf8.elementsEqual(mid.utf8) {
                    return fail("chunk_overwrite_detected")
                }
                mid = reread
            }

            if mid.isEmpty && maxObservedContentBytes > 0 {
                if richText {
                    hooks.sleepUs(25_000)
                    retryReadsCount += 1
                    if let issue = hooks.contextIssueAfterWrite() {
                        return fail(issue)
                    }
                    guard let reread = hooks.readText(prefix).map({ ComposerReadbackEquivalence.normalizeLineEndings($0) }) else {
                        return fail("write_unverified_unreadable")
                    }
                    mid = reread
                }
                if mid.isEmpty {
                    return fail("write_unverified_state_lost")
                }
            }

            var candidateEvidence = evidence
            var match = ComposerReadbackEquivalence.matchPrefix(
                expectedPrefix: prefix,
                observed: mid,
                richText: richText,
                stepIndex: totalStepsPosted,
                evidence: &candidateEvidence
            )
            if (!match.matched || match.matchedContentUTF8Bytes < maxObservedContentBytes) && richText {
                for _ in 0..<2 {
                    hooks.sleepUs(25_000)
                    retryReadsCount += 1
                    if let issue = hooks.contextIssueAfterWrite() {
                        return fail(issue)
                    }
                    guard let reread = hooks.readText(prefix).map({ ComposerReadbackEquivalence.normalizeLineEndings($0) }) else {
                        return fail("write_unverified_unreadable")
                    }
                    if reread.isEmpty && maxObservedContentBytes > 0 {
                        return fail("write_unverified_state_lost")
                    }
                    var retryEvidence = evidence
                    let retryMatch = ComposerReadbackEquivalence.matchPrefix(
                        expectedPrefix: prefix,
                        observed: reread,
                        richText: true,
                        stepIndex: totalStepsPosted,
                        evidence: &retryEvidence
                    )
                    match = retryMatch
                    candidateEvidence = retryEvidence
                    if retryMatch.matched && retryMatch.matchedContentUTF8Bytes >= maxObservedContentBytes {
                        break
                    }
                }
            }

            guard match.matched, match.matchedContentUTF8Bytes >= maxObservedContentBytes else {
                if match.mismatchReason == "newline_slot_shrunk_after_expansion" {
                    evidence.sawNewlineShrinkage = true
                } else if match.mismatchReason == "newline_run_exceeded_expected" {
                    evidence.sawNewlineExpansionBeyondExpected = true
                }
                return fail("chunk_overwrite_detected")
            }
            evidence = candidateEvidence
            if match.usedRichTextEquivalence {
                usedEquiv = true
            }
            maxObservedContentBytes = match.matchedContentUTF8Bytes

            if richText && maxObservedContentBytes > 0 {
                let prefixContentBytes = ComposerReadbackEquivalence.contentUTF8ByteCount(prefix, richText: true)
                let lagBytes = prefixContentBytes - maxObservedContentBytes
                let needBackpressure = (lagBytes > 96) || (chunk == "\n" && lagBytes > 32)
                if needBackpressure {
                    for _ in 0..<3 {
                        hooks.sleepUs(25_000)
                        backpressureWaitsCount += 1
                        if let issue = hooks.contextIssueAfterWrite() {
                            return fail(issue)
                        }
                        guard let refreshed = hooks.readText(prefix).map({ ComposerReadbackEquivalence.normalizeLineEndings($0) }) else {
                            return fail("write_unverified_unreadable")
                        }
                        if refreshed.isEmpty {
                            return fail("write_unverified_state_lost")
                        }
                        var bpEvidence = evidence
                        let bpMatch = ComposerReadbackEquivalence.matchPrefix(
                            expectedPrefix: prefix,
                            observed: refreshed,
                            richText: true,
                            stepIndex: totalStepsPosted,
                            evidence: &bpEvidence
                        )
                        guard bpMatch.matched, bpMatch.matchedContentUTF8Bytes >= maxObservedContentBytes else {
                            return fail("chunk_overwrite_detected")
                        }
                        evidence = bpEvidence
                        if bpMatch.usedRichTextEquivalence {
                            usedEquiv = true
                        }
                        maxObservedContentBytes = bpMatch.matchedContentUTF8Bytes
                        if prefixContentBytes - maxObservedContentBytes <= 48 {
                            break
                        }
                    }
                }
            }
        }

        return ChunkedWriteOutcome(
            ok: true,
            detail: nil,
            sawText: maxObservedContentBytes > 0,
            prefixWrittenUTF16: prefix.utf16.count,
            totalStepsPosted: totalStepsPosted,
            maxObservedContentBytes: maxObservedContentBytes,
            retryReadsCount: retryReadsCount,
            backpressureWaitsCount: backpressureWaitsCount,
            usedRichTextEquivalence: usedEquiv,
            beforeFirstWrite: false,
            evidence: evidence
        )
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

    /// 直接从磁盘读取 Info.plist 的 CFBundleIdentifier，避免 Bundle(url:) 内存缓存污染或延迟。
    static func readBundleIdentifierFromDisk(_ appURL: URL) -> String {
        let plistURL = appURL.appendingPathComponent("Contents/Info.plist")
        if let data = try? Data(contentsOf: plistURL),
           let plist = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any],
           let bid = plist["CFBundleIdentifier"] as? String {
            return bid.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return Bundle(url: appURL)?.bundleIdentifier ?? ""
    }

    /// 已知宿主会在建窗时自行激活。资源目录或脚本内容变化无法证明静默启动安全，
    /// 严格模式只按已核验的宿主身份拒绝建窗，避免老调用方或新版本布局绕过保护。
    static func inspectPackagedSelfActivationRisk(bundleId: String) -> (risky: Bool, guidance: String?) {
        guard bundleId.caseInsensitiveCompare("com.google.antigravity") == .orderedSame else {
            return (false, nil)
        }
        let msg = "Antigravity may activate itself when creating a window. No launch was requested. If a delivery is waiting, open the target session before its deadline without resending."
        return (true, msg)
    }

    private static func resolveAppBundleURL(appName: String, appPath: String?) -> URL? {
        if let p = appPath, !p.isEmpty, FileManager.default.fileExists(atPath: p) {
            return URL(fileURLWithPath: p)
        }
        let fm = FileManager.default
        let clean = appName.hasSuffix(".app") ? appName : "\(appName).app"
        let candidates = [
            "/Applications/\(clean)",
            (NSHomeDirectory() as NSString).appendingPathComponent("Applications/\(clean)"),
            "/System/Applications/\(clean)",
        ]
        for c in candidates where fm.fileExists(atPath: c) {
            return URL(fileURLWithPath: c)
        }
        if let bid = knownBundleIds[appName.lowercased()],
           let u = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bid) {
            return u
        }
        return nil
    }

    private static func axWindowCount(pid: Int32) -> Int {
        let appElem = AXUIElementCreateApplication(pid)
        AXUIElementSetAttributeValue(appElem, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        var ref: CFTypeRef?
        if AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &ref) == .success,
           let wins = ref as? [AXUIElement] {
            return wins.count
        }
        return 0
    }

    /// 通过 CoreGraphics 枚举包含隐藏/离屏在内的进程标准主窗口（layer==0 且尺寸>=200x120），
    /// 解决隐藏态启动（cfg.hides=true）或未授予 AX 权限直跑时 kAXWindowsAttribute 暂为空的问题。
    private static func cgStandardWindowCount(pid: Int32) -> Int {
        guard let rawList = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return 0
        }
        var count = 0
        for item in rawList {
            guard let ownerPid = item[kCGWindowOwnerPID as String] as? Int32, ownerPid == pid else { continue }
            let layer = (item[kCGWindowLayer as String] as? Int) ?? 0
            guard layer == 0 else { continue }
            if let b = item[kCGWindowBounds as String] as? [String: Any] {
                let w = (b["Width"] as? Double) ?? Double((b["Width"] as? Int) ?? 0)
                let h = (b["Height"] as? Double) ?? Double((b["Height"] as? Int) ?? 0)
                if w >= 200 && h >= 120 {
                    count += 1
                }
            }
        }
        return count
    }

    // MARK: - 写前截止时间、取消哨兵、调用方存活检测与严格跨进程 PID 锁

    enum ExecutionPreflightStopReason: String, Equatable {
        case cancelled = "preflight_cancelled"
        case timeout = "preflight_timeout"
        case callerGone = "preflight_caller_gone"
        case lockFailed = "preflight_lock_failed"

        var switchDecision: String {
            switch self {
            case .lockFailed:
                return "blocked_lock_failed"
            case .cancelled, .timeout, .callerGone:
                return "blocked_cancelled_or_timeout"
            }
        }
    }

    enum CrossProcessPidLockError: Error, Equatable {
        case cancelled
        case timeout
        case callerGone
        case lockFailed(errnoCode: Int32, operation: String)

        var detail: String {
            switch self {
            case .cancelled: return ExecutionPreflightStopReason.cancelled.rawValue
            case .timeout: return ExecutionPreflightStopReason.timeout.rawValue
            case .callerGone: return ExecutionPreflightStopReason.callerGone.rawValue
            case .lockFailed: return ExecutionPreflightStopReason.lockFailed.rawValue
            }
        }

        var switchDecision: String {
            switch self {
            case .lockFailed: return ExecutionPreflightStopReason.lockFailed.switchDecision
            case .cancelled, .timeout, .callerGone: return ExecutionPreflightStopReason.cancelled.switchDecision
            }
        }
    }

    struct ParsedExecutionControlArgs: Equatable {
        let appName: String?
        let targetPid: Int32?
        let timeoutSeconds: Double?
        let deadlineEpoch: Double?
        let cancelFilePath: String?
        let callerPid: Int32?
    }

    /// 所有需要消费后续 1 个值参数的 CLI 选项集合（CommandDispatcher 与 GUIServer 共用单一来源，防止正文值误触发开关解析）。
    static let cliValueFlags: Set<String> = [
        "--app", "-a", "--pid", "--window", "-w", "--title", "--session", "--session-title",
        "--text", "--file", "-f", "--out", "-o", "--display", "-d", "--x", "--y",
        "--min-seconds", "--min", "--min-idle", "--timeout", "--depth", "--max-nodes",
        "--cmd", "--command", "--subtitle", "-s", "--body", "-b", "--task", "-t", "--id",
        "--app-path", "--args-json", "--wait-window",
        "--deadline-epoch", "--cancel-file", "--caller-pid",
        "--attempt-id", "--submit-proof-file",
        "--receipt-id", "--conversation-id", "--message-id", "--expected-full-sha256",
        "--expected-sha256", "--expected-top-sha256",
        "--expected-paragraph-lengths", "--expected-text-len",
        "--max-age", "--claim-token", "--reauthorize-focus-abort",
    ]

    static func cliFlagValue(_ args: [String], _ names: String...) -> String? {
        var i = 1
        while i < args.count {
            let arg = args[i]
            if names.contains(arg) {
                return (i + 1 < args.count) ? args[i + 1] : nil
            }
            if cliValueFlags.contains(arg) {
                i += 2
            } else {
                i += 1
            }
        }
        return nil
    }

    static func parseExecutionControlArgs(_ args: [String]) -> ParsedExecutionControlArgs {
        let appName = cliFlagValue(args, "--app", "-a")
        let targetPid = cliFlagValue(args, "--pid").flatMap(Int32.init)
        let timeoutSeconds = cliFlagValue(args, "--timeout").flatMap(Double.init)
        let deadlineEpoch = cliFlagValue(args, "--deadline-epoch").flatMap(Double.init)
        let cancelFilePath = cliFlagValue(args, "--cancel-file")
        let callerPid = cliFlagValue(args, "--caller-pid").flatMap(Int32.init)
        return ParsedExecutionControlArgs(
            appName: appName,
            targetPid: targetPid,
            timeoutSeconds: timeoutSeconds,
            deadlineEpoch: deadlineEpoch,
            cancelFilePath: cancelFilePath,
            callerPid: callerPid
        )
    }

    /// 合并相对 `--timeout` 与绝对 `--deadline-epoch`（以及可选已算出的 `deadlineDate`），始终取最早者作为最终截止时间。
    static func resolveEffectiveDeadline(
        timeoutSeconds: Double? = nil,
        deadlineEpoch: Double? = nil,
        deadlineDate: Date? = nil,
        now: Date = Date()
    ) -> Date? {
        var best: Date? = deadlineDate
        if let t = timeoutSeconds, t.isFinite, t > 0 {
            let cand = now.addingTimeInterval(t)
            best = best.map { min($0, cand) } ?? cand
        }
        if let ep = deadlineEpoch, ep.isFinite {
            let cand = Date(timeIntervalSince1970: ep)
            best = best.map { min($0, cand) } ?? cand
        }
        return best
    }

    static func isCancelFilePresent(_ cancelFilePath: String?) -> Bool {
        guard let path = cancelFilePath, !path.isEmpty else { return false }
        return FileManager.default.fileExists(atPath: path)
    }

    static func isCallerPidGone(_ callerPid: Int32?) -> Bool {
        guard let pid = callerPid, pid > 0 else { return false }
        errno = 0
        if Darwin.kill(pid, 0) == 0 {
            return false
        }
        return errno == ESRCH
    }

    /// 统一取消检查器：检查取消哨兵文件、`callerPid` 存活（`ESRCH`）以及可选扩展检查（如 client socket 断开）。
    static func makeExecutionCancelChecker(
        cancelFile: String? = nil,
        callerPid: Int32? = nil,
        extraCheck: (() -> Bool)? = nil
    ) -> () -> Bool {
        return {
            if isCancelFilePresent(cancelFile) {
                return true
            }
            if isCallerPidGone(callerPid) {
                return true
            }
            if let extra = extraCheck, extra() {
                return true
            }
            return false
        }
    }

    static func evaluatePreflightStopReason(
        deadline: Date? = nil,
        cancelFile: String? = nil,
        callerPid: Int32? = nil,
        shouldCancel: (() -> Bool)? = nil,
        isClientDisconnected: (() -> Bool)? = nil,
        now: Date = Date()
    ) -> ExecutionPreflightStopReason? {
        if isCancelFilePresent(cancelFile) {
            return .cancelled
        }
        if let cancel = shouldCancel, cancel() {
            return .cancelled
        }
        if let dl = deadline, now >= dl {
            return .timeout
        }
        if isCallerPidGone(callerPid) {
            return .callerGone
        }
        if let disconnected = isClientDisconnected, disconnected() {
            return .callerGone
        }
        return nil
    }

    static func buildPreflightRejectionJSON(
        command: String,
        args: [String],
        stop: ExecutionPreflightStopReason,
        enqueuedAt: Date? = nil
    ) -> String {
        let ctrl = parseExecutionControlArgs(args)
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        if command == "launch-app" {
            let frontName = NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
            let elapsedMs = enqueuedAt.map { max(0, Int(Date().timeIntervalSince($0) * 1000.0)) } ?? 0
            let cleanLookup = (ctrl.appName ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let normKey = cleanLookup.hasSuffix(".app") ? String(cleanLookup.dropLast(4)) : cleanLookup
            let expectedBid = knownBundleIds[normKey] ?? ""
            let dto = LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: ctrl.appName ?? "",
                pid: nil,
                launched: false,
                alreadyRunning: false,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: frontName,
                frontmostAfter: frontName,
                focusStolen: false,
                activationObserved: false,
                expectedBundleId: expectedBid,
                observedBundleId: "",
                elapsedMs: elapsedMs,
                detail: stop.rawValue
            )
            if let data = try? enc.encode(dto), let text = String(data: data, encoding: .utf8) {
                return text + "\n"
            }
            return "{\"action\":\"launch-app\",\"detail\":\"\(stop.rawValue)\",\"ok\":false}\n"
        }
        let dto = ActionResultDTO(
            ok: false,
            action: command,
            detail: stop.rawValue,
            app: ctrl.appName,
            pid: ctrl.targetPid,
            path: nil,
            sessionSwitched: false,
            originalSessionRestored: false,
            restoreVerified: false,
            originalSessionLabel: nil,
            switchDecision: stop.switchDecision,
            restoreDetail: nil
        )
        if let data = try? enc.encode(dto), let text = String(data: data, encoding: .utf8) {
            return text + "\n"
        }
        return "{\"action\":\"\(command)\",\"detail\":\"\(stop.rawValue)\",\"ok\":false}\n"
    }

    private final class ExecutionControlTracker {
        private let lock = NSLock()
        private let cancelFile: String?
        private let callerPid: Int32?
        private let explicitShouldCancel: (() -> Bool)?
        private let isClientDisconnected: (() -> Bool)?
        private var sawExplicitCancel = false
        private var sawCallerGone = false

        init(
            cancelFile: String?,
            callerPid: Int32?,
            explicitShouldCancel: (() -> Bool)?,
            isClientDisconnected: (() -> Bool)?
        ) {
            self.cancelFile = cancelFile
            self.callerPid = callerPid
            self.explicitShouldCancel = explicitShouldCancel
            self.isClientDisconnected = isClientDisconnected
        }

        func makeShouldCancelClosure() -> () -> Bool {
            return { [self] in
                if DesktopActor.isCancelFilePresent(cancelFile) {
                    lock.lock()
                    sawExplicitCancel = true
                    lock.unlock()
                    return true
                }
                if let explicit = explicitShouldCancel, explicit() {
                    lock.lock()
                    sawExplicitCancel = true
                    lock.unlock()
                    return true
                }
                if DesktopActor.isCallerPidGone(callerPid) || (isClientDisconnected?() == true) {
                    lock.lock()
                    sawCallerGone = true
                    lock.unlock()
                    return true
                }
                return false
            }
        }

        func wasCallerGoneOnly() -> Bool {
            lock.lock()
            let onlyCaller = sawCallerGone && !sawExplicitCancel
            lock.unlock()
            return onlyCaller
        }
    }

    /// 可测试注入的跨进程 flock 系统调用钩子（生产默认直调 POSIX flock）。
    static var crossProcessFlockProvider: (Int32, Int32) -> Int32 = { fd, op in
        synapseFlock(fd, op)
    }

    static func resolveCrossProcessLockDirectory() -> String {
        if let customHome = ProcessInfo.processInfo.environment["SYNAPSE_HOME"], !customHome.isEmpty {
            return (customHome as NSString).appendingPathComponent("locks")
        }
        return (NSHomeDirectory() as NSString).appendingPathComponent("Library/Caches/local.agent-synapse/locks")
    }

    /// 冷启动目标桌面 App 并等待其 AX 窗口（以及可选的原会话输入框）真正就绪；全程高频采样前台进程，真实记录是否抢前台（focusStolen）。
    static func launchApp(
        appName: String,
        appPath: String? = nil,
        extraArgs: [String] = [],
        waitWindowSeconds: Double = 25.0,
        noActivate: Bool = true,
        allowSelfActivate: Bool = false,
        windowTitle: String? = nil,
        sessionTitle: String? = nil,
        waitComposer: Bool = false,
        deadlineDate: Date? = nil,
        deadlineEpoch: Double? = nil,
        cancelFilePath: String? = nil,
        callerPid: Int32? = nil,
        shouldCancel: (() -> Bool)? = nil,
        isClientDisconnected: (() -> Bool)? = nil
    ) -> LaunchAppResultDTO {
        let t0 = Date()
        let effectiveDeadline = resolveEffectiveDeadline(
            timeoutSeconds: nil,
            deadlineEpoch: deadlineEpoch,
            deadlineDate: deadlineDate,
            now: t0
        )
        let isolatedLaunch = (appPath != nil && !(appPath?.isEmpty ?? true)) || !extraArgs.isEmpty
        let needComposerWait = waitComposer || (sessionTitle != nil && !(sessionTitle?.isEmpty ?? true))
        let cleanLookup = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let normKey = cleanLookup.hasSuffix(".app") ? String(cleanLookup.dropLast(4)) : cleanLookup
        let expectedBid = knownBundleIds[normKey] ?? ""
        let front0 = NSWorkspace.shared.frontmostApplication
        let front0Name = front0?.localizedName ?? ""
        let front0Pid = front0?.processIdentifier ?? 0

        let preflightReasonProvider: () -> String? = {
            evaluatePreflightStopReason(
                deadline: effectiveDeadline,
                cancelFile: cancelFilePath,
                callerPid: callerPid,
                shouldCancel: shouldCancel,
                isClientDisconnected: isClientDisconnected
            )?.rawValue
        }

        // 进入任何 Bundle 解析或 LaunchServices 调用前先做一次写前/冷启前门禁
        if let reason = preflightReasonProvider() {
            return LaunchAppResultDTO(
                ok: false,
                action: "launch-app",
                app: appName,
                pid: nil,
                launched: false,
                alreadyRunning: false,
                windowCount: 0,
                composerReady: false,
                frontmostBefore: front0Name,
                frontmostAfter: front0Name,
                focusStolen: false,
                activationObserved: false,
                expectedBundleId: expectedBid,
                observedBundleId: "",
                elapsedMs: 0,
                detail: reason
            )
        }

        let resolvedAppURL = resolveAppBundleURL(appName: appName, appPath: appPath)
        let diskBundleId = resolvedAppURL.map { readBundleIdentifierFromDisk($0) } ?? ""
        let effectiveExpectedBid = !expectedBid.isEmpty ? expectedBid : diskBundleId

        let actLock = NSLock()
        var activationObserved = false
        var trackedPid: Int32 = 0
        let observer = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: nil
        ) { note in
            guard let actApp = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication else { return }
            let apid = actApp.processIdentifier
            let abid = actApp.bundleIdentifier ?? ""
            actLock.lock()
            let matchesPid = (trackedPid > 0 && apid == trackedPid && front0Pid != apid)
            let matchesBid = (!effectiveExpectedBid.isEmpty && abid.caseInsensitiveCompare(effectiveExpectedBid) == .orderedSame && front0Pid != apid)
            if matchesPid || matchesBid {
                activationObserved = true
            }
            actLock.unlock()
        }
        defer { NSWorkspace.shared.notificationCenter.removeObserver(observer) }

        let hooks = LaunchFlowHooks(
            frontmostSnapshot: {
                let cur = NSWorkspace.shared.frontmostApplication
                return (cur?.localizedName ?? "", cur?.processIdentifier ?? 0)
            },
            resolveRunningCandidate: {
                guard let app = WindowInspector.resolveApp(name: appName, pid: nil),
                      !app.isTerminated,
                      WindowInspector.isPidAlive(app.processIdentifier) else {
                    return nil
                }
                return LaunchRunningCandidate(
                    pid: app.processIdentifier,
                    localizedName: app.localizedName ?? appName,
                    bundleId: app.bundleIdentifier ?? ""
                )
            },
            isPidAlive: { pid in
                guard WindowInspector.isPidAlive(pid),
                      let app = NSRunningApplication(processIdentifier: pid) else {
                    return false
                }
                return !app.isTerminated
            },
            isPidHidden: { pid in
                NSRunningApplication(processIdentifier: pid)?.isHidden ?? false
            },
            unhidePid: { pid in
                NSRunningApplication(processIdentifier: pid)?.unhide()
            },
            ensureAccessibility: { pid in
                let appElem = AXUIElementCreateApplication(pid)
                AXTreeReader.ensureElectronAccessibility(appElem: appElem)
            },
            countWindows: { pid in
                max(axWindowCount(pid: pid), cgStandardWindowCount(pid: pid))
            },
            inspectBundle: {
                guard let url = resolvedAppURL else {
                    return LaunchBundleInspection(
                        found: false,
                        observedBundleId: "",
                        hasPackagedSelfActivationRisk: false,
                        riskGuidance: nil
                    )
                }
                let bid = readBundleIdentifierFromDisk(url)
                let risk = inspectPackagedSelfActivationRisk(bundleId: bid.isEmpty ? expectedBid : bid)
                return LaunchBundleInspection(
                    found: true,
                    observedBundleId: bid,
                    hasPackagedSelfActivationRisk: risk.risky,
                    riskGuidance: risk.guidance
                )
            },
            setTrackedPid: { pid in
                actLock.lock()
                trackedPid = pid
                actLock.unlock()
            },
            readActivationObserved: {
                actLock.lock()
                let v = activationObserved
                actLock.unlock()
                return v
            },
            openApplication: {
                guard let url = resolvedAppURL else {
                    return LaunchSpawnOutcome(pid: nil, localizedName: appName, bundleId: "", errorMessage: "app_bundle_not_found")
                }
                let cfg = NSWorkspace.OpenConfiguration()
                cfg.activates = !noActivate
                if noActivate {
                    cfg.hides = true
                }
                cfg.addsToRecentItems = false
                cfg.promptsUserIfNeeded = false
                if isolatedLaunch {
                    cfg.createsNewApplicationInstance = true
                    cfg.arguments = extraArgs
                }
                let sem = DispatchSemaphore(value: 0)
                var launchedApp: NSRunningApplication?
                var launchErr: Error?
                NSWorkspace.shared.openApplication(at: url, configuration: cfg) { app, err in
                    launchedApp = app
                    launchErr = err
                    sem.signal()
                }
                let spawnWaitSec = effectiveDeadline.map { min(12.0, max(0.05, $0.timeIntervalSinceNow)) } ?? 12.0
                _ = sem.wait(timeout: .now() + spawnWaitSec)
                guard let running = launchedApp else {
                    return LaunchSpawnOutcome(
                        pid: nil,
                        localizedName: appName,
                        bundleId: "",
                        errorMessage: launchErr?.localizedDescription ?? "open_application_failed"
                    )
                }
                return LaunchSpawnOutcome(
                    pid: running.processIdentifier,
                    localizedName: running.localizedName ?? appName,
                    bundleId: running.bundleIdentifier ?? "",
                    errorMessage: nil
                )
            },
            prepareComposer: { pid, resolvedName, _ in
                let prep = AXTreeReader.prepareSessionComposerForColdStart(
                    appName: resolvedName,
                    pid: pid,
                    windowTitle: windowTitle,
                    sessionTitle: sessionTitle,
                    allowFlash: !noActivate,
                    allowSidebarSwitch: false
                )
                return LaunchComposerPrepOutcome(ready: prep.ready, switched: prep.switched, detail: prep.detail)
            },
            pollStep: { sec in
                RunLoop.current.run(until: Date().addingTimeInterval(sec))
            },
            nowMs: {
                Int(Date().timeIntervalSince(t0) * 1000.0)
            }
        )

        let combinedCancel = makeExecutionCancelChecker(
            cancelFile: cancelFilePath,
            callerPid: callerPid,
            extraCheck: { (shouldCancel?() == true) || (isClientDisconnected?() == true) }
        )

        return evaluateAndExecuteLaunch(
            appName: appName,
            expectedBundleId: expectedBid,
            isolatedLaunch: isolatedLaunch,
            waitWindowSeconds: waitWindowSeconds,
            noActivate: noActivate,
            allowSelfActivate: allowSelfActivate,
            needComposerWait: needComposerWait,
            hooks: hooks,
            deadline: effectiveDeadline,
            shouldCancel: combinedCancel,
            preflightBlockReason: preflightReasonProvider
        )
    }

    /// 跨进程按目标 PID 串行化后台投递与临时会话切回：
    /// - 严格禁止无锁执行：锁目录创建失败、`open` 返回 `fd < 0` 或 `flock` 返回非 `EWOULDBLOCK`/`EAGAIN`/`EINTR` 系统错误时，
    ///   绝不执行 `body()`，直接返回 `.failure(.lockFailed(...))`；
    /// - 使用非阻塞 `LOCK_EX | LOCK_NB` 轮询获取锁，等待期间持续检查 `deadline`、`cancelFile`、`callerPid`、`shouldCancel` 与 client socket 断开信号；
    /// - 持锁成功后进入 `body()` 前再复核一次，避免临界过线仍进入写入。
    static func withCrossProcessPidLock<T>(
        pid: Int32,
        deadline: Date? = nil,
        cancelFile: String? = nil,
        callerPid: Int32? = nil,
        shouldCancel: (() -> Bool)? = nil,
        isClientDisconnected: (() -> Bool)? = nil,
        pollIntervalUs: useconds_t = 15_000,
        _ body: () throws -> T
    ) rethrows -> Result<T, CrossProcessPidLockError> {
        func mapStop(_ stop: ExecutionPreflightStopReason) -> CrossProcessPidLockError {
            switch stop {
            case .cancelled: return .cancelled
            case .timeout: return .timeout
            case .callerGone: return .callerGone
            case .lockFailed: return .lockFailed(errnoCode: EIO, operation: "preflight")
            }
        }

        if let stop = evaluatePreflightStopReason(
            deadline: deadline,
            cancelFile: cancelFile,
            callerPid: callerPid,
            shouldCancel: shouldCancel,
            isClientDisconnected: isClientDisconnected
        ) {
            return .failure(mapStop(stop))
        }

        let baseDir = resolveCrossProcessLockDirectory()
        do {
            try FileManager.default.createDirectory(atPath: baseDir, withIntermediateDirectories: true)
        } catch {
            var isDir: ObjCBool = false
            if !FileManager.default.fileExists(atPath: baseDir, isDirectory: &isDir) || !isDir.boolValue {
                return .failure(.lockFailed(errnoCode: errno != 0 ? errno : EACCES, operation: "mkdir"))
            }
        }

        let lockPath = (baseDir as NSString).appendingPathComponent("pid-\(pid).lock")
        errno = 0
        let fd = Darwin.open(lockPath, O_CREAT | O_RDWR | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            let err = errno != 0 ? errno : EACCES
            return .failure(.lockFailed(errnoCode: err, operation: "open"))
        }

        var locked = false
        defer {
            if locked {
                _ = crossProcessFlockProvider(fd, LOCK_UN)
            }
            Darwin.close(fd)
        }

        let baseStepUs = max(useconds_t(1_000), pollIntervalUs)
        while true {
            if let stop = evaluatePreflightStopReason(
                deadline: deadline,
                cancelFile: cancelFile,
                callerPid: callerPid,
                shouldCancel: shouldCancel,
                isClientDisconnected: isClientDisconnected
            ) {
                return .failure(mapStop(stop))
            }

            errno = 0
            let rc = crossProcessFlockProvider(fd, LOCK_EX | LOCK_NB)
            if rc == 0 {
                locked = true
                break
            }
            let err = errno
            if err == EINTR {
                continue
            }
            if err == EWOULDBLOCK || err == EAGAIN {
                var sleepStep = baseStepUs
                if let dl = deadline {
                    let rem = dl.timeIntervalSinceNow
                    if rem <= 0 {
                        return .failure(.timeout)
                    }
                    sleepStep = useconds_t(min(Double(baseStepUs), max(1_000.0, rem * 1_000_000.0)))
                }
                usleep(sleepStep)
                continue
            }
            return .failure(.lockFailed(errnoCode: err, operation: "flock"))
        }

        if let stop = evaluatePreflightStopReason(
            deadline: deadline,
            cancelFile: cancelFile,
            callerPid: callerPid,
            shouldCancel: shouldCancel,
            isClientDisconnected: isClientDisconnected
        ) {
            return .failure(mapStop(stop))
        }

        return .success(try body())
    }

    /// 后台投递统一协调入口：
    /// 组合跨进程 PID 文件锁（严格失败拒发 + 非阻塞轮询响应截止/取消/调用方失联）+ AXTreeReader 进程内 PID 锁 +
    /// 前台禁切/后台临时切 B→每步复核→投递→自动核验恢复 A，并将 `SessionSwitchReport` 完整透传至结构化 `ActionResultDTO`。
    static func deliverBackgroundMessage(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String? = nil,
        text: String,
        dryRun: Bool = false,
        allowFlash: Bool = false,
        noSubmit: Bool = false,
        minIdleSeconds: Double = 0.0,
        strictAtomic: Bool = false,
        timeoutSeconds: Double? = nil,
        deadlineDate: Date? = nil,
        deadlineEpoch: Double? = nil,
        cancelFilePath: String? = nil,
        callerPid: Int32? = nil,
        shouldCancel: (() -> Bool)? = nil,
        isClientDisconnected: (() -> Bool)? = nil,
        attemptId: String? = nil,
        submitProofFile: String? = nil
    ) -> ActionResultDTO {
        let effectiveDeadline = resolveEffectiveDeadline(
            timeoutSeconds: timeoutSeconds,
            deadlineEpoch: deadlineEpoch,
            deadlineDate: deadlineDate
        )
        let tracker = ExecutionControlTracker(
            cancelFile: cancelFilePath,
            callerPid: callerPid,
            explicitShouldCancel: shouldCancel,
            isClientDisconnected: isClientDisconnected
        )
        let lockOutcome: Result<ActionResultDTO, CrossProcessPidLockError> = withCrossProcessPidLock(
            pid: pid,
            deadline: effectiveDeadline,
            cancelFile: cancelFilePath,
            callerPid: callerPid,
            shouldCancel: shouldCancel,
            isClientDisconnected: isClientDisconnected
        ) {
            let detailed = AXTreeReader.backgroundSendDetailed(
                appName: appName,
                pid: pid,
                windowTitle: windowTitle,
                sessionTitle: sessionTitle,
                text: text,
                dryRun: dryRun,
                allowFlash: allowFlash,
                noSubmit: noSubmit,
                minIdleSeconds: minIdleSeconds,
                strictAtomic: strictAtomic,
                deadline: effectiveDeadline,
                shouldCancel: tracker.makeShouldCancelClosure(),
                attemptId: attemptId,
                submitProofFile: submitProofFile
            )
            let base = detailed.actionResult
            let rep = detailed.switchReport
            var finalDetail = base.detail
            if !base.ok && finalDetail == ExecutionPreflightStopReason.cancelled.rawValue && tracker.wasCallerGoneOnly() {
                finalDetail = ExecutionPreflightStopReason.callerGone.rawValue
            }
            return ActionResultDTO(
                ok: base.ok,
                action: base.action,
                detail: finalDetail,
                app: base.app,
                pid: base.pid,
                path: base.path,
                sessionSwitched: rep.sessionSwitched,
                originalSessionRestored: rep.originalSessionRestored,
                restoreVerified: rep.restoreVerified,
                originalSessionLabel: rep.originalSessionLabel,
                switchDecision: rep.switchDecision,
                restoreDetail: rep.restoreDetail,
                readbackFailure: base.readbackFailure
            )
        }
        switch lockOutcome {
        case .success(let dto):
            return dto
        case .failure(let err):
            return ActionResultDTO(
                ok: false,
                action: "bg-send",
                detail: err.detail,
                app: appName,
                pid: pid,
                path: nil,
                sessionSwitched: false,
                originalSessionRestored: false,
                restoreVerified: false,
                originalSessionLabel: nil,
                switchDecision: err.switchDecision,
                restoreDetail: nil
            )
        }
    }

    /// 受保护精确残文撤回协调入口（跨进程 PID 文件锁 + 原单绑定规范化一次性租约，严禁通用强制清空或无回执清理）。
    static func retractExactResidue(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String,
        receiptId: String,
        conversationId: String,
        messageId: String,
        expectedFullSha256: String,
        expectedSha256: String,
        expectedTextLen: Int,
        expectedTopSha256: String,
        expectedParagraphLengths: [Int],
        claimDir: String,
        claimToken: String,
        reauthorizedFocusAbort: String? = nil,
        reauthorizedStartCaret: Bool = false,
        visitInBackground: Bool = false,
        dryRun: Bool = false,
        requireBackground: Bool = true,
        timeoutSeconds: Double? = nil,
        deadlineDate: Date? = nil,
        deadlineEpoch: Double? = nil,
        cancelFilePath: String? = nil,
        callerPid: Int32? = nil,
        shouldCancel: (() -> Bool)? = nil,
        isClientDisconnected: (() -> Bool)? = nil
    ) -> AXTreeReader.RetractResidueResultDTO {
        let effectiveDeadline = resolveEffectiveDeadline(
            timeoutSeconds: timeoutSeconds,
            deadlineEpoch: deadlineEpoch,
            deadlineDate: deadlineDate
        )
        let tracker = ExecutionControlTracker(
            cancelFile: cancelFilePath,
            callerPid: callerPid,
            explicitShouldCancel: shouldCancel,
            isClientDisconnected: isClientDisconnected
        )
        let lockOutcome: Result<AXTreeReader.RetractResidueResultDTO, CrossProcessPidLockError> = withCrossProcessPidLock(
            pid: pid,
            deadline: effectiveDeadline,
            cancelFile: cancelFilePath,
            callerPid: callerPid,
            shouldCancel: shouldCancel,
            isClientDisconnected: isClientDisconnected
        ) {
            AXTreeReader.retractExactResidue(
                appName: appName,
                pid: pid,
                windowTitle: windowTitle,
                sessionTitle: sessionTitle,
                receiptId: receiptId,
                conversationId: conversationId,
                messageId: messageId,
                expectedFullSha256: expectedFullSha256,
                expectedSha256: expectedSha256,
                expectedTextLen: expectedTextLen,
                expectedTopSha256: expectedTopSha256,
                expectedParagraphLengths: expectedParagraphLengths,
                claimDir: claimDir,
                claimToken: claimToken,
                reauthorizedFocusAbort: reauthorizedFocusAbort,
                reauthorizedStartCaret: reauthorizedStartCaret,
                visitInBackground: visitInBackground,
                dryRun: dryRun,
                requireBackground: requireBackground,
                deadline: effectiveDeadline,
                shouldCancel: tracker.makeShouldCancelClosure()
            )
        }
        switch lockOutcome {
        case .success(let dto):
            return dto
        case .failure(let err):
            let canonicalClaim = (claimDir as NSString).appendingPathComponent("\(receiptId).json")
            return AXTreeReader.RetractResidueResultDTO(
                ok: false,
                action: "retract-residue",
                state: "aborted_before_delete",
                detail: err.detail,
                app: appName,
                pid: pid,
                session: sessionTitle,
                receiptId: receiptId,
                claimToken: claimToken,
                dryRun: dryRun,
                alreadyEmpty: false,
                deleted: false,
                verifiedEmpty: false,
                selectionVerified: false,
                targetInBackground: false,
                focusStolen: false,
                composerCandidateCount: nil,
                focusedElementMatchesComposer: nil,
                observedLength: nil,
                observedSha256: nil,
                observedTopLength: nil,
                observedTopSha256: nil,
                observedParagraphLengths: nil,
                observedNumberOfCharacters: nil,
                observedSelectedRange: nil,
                observedSelectedTextLength: nil,
                claimFile: canonicalClaim
            )
        }
    }
}
