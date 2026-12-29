import AppKit
import ApplicationServices
import Carbon.HIToolbox
import CoreGraphics
import Foundation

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
    static func sendKeyToPid(_ combo: String, pid: Int32) -> ActionResultDTO {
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
        down.postToPid(pid)
        usleep(25_000)
        up.postToPid(pid)
        return ActionResultDTO(ok: true, action: "key", detail: "postToPid:\(combo)", app: nil, pid: pid, path: nil)
    }

    /// 进程定向 Unicode 文本投递（CGEvent.keyboardSetUnicodeString + postToPid，不抢焦点）
    static func typeUnicodeToPid(_ text: String, pid: Int32) -> Bool {
        guard let src = CGEventSource(stateID: .hidSystemState) else { return false }
        let utf16 = Array(text.utf16)
        // 分块投递（每次最多 16 UTF-16 单元，兼容 macOS CGEvent 单事件上限）
        var idx = 0
        while idx < utf16.count {
            let end = min(idx + 16, utf16.count)
            var slice = Array(utf16[idx..<end])
            guard let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
                  let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) else {
                return false
            }
            down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
            up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
            down.postToPid(pid)
            usleep(12_000)
            up.postToPid(pid)
            usleep(12_000)
            idx = end
        }
        return true
    }

    static func sendKey(_ combo: String) -> ActionResultDTO {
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

    static func pasteText(_ text: String, preserveClipboard: Bool = true) -> ActionResultDTO {
        let pb = NSPasteboard.general
        let saved = preserveClipboard ? ClipboardSnapshot.capture(from: pb) : nil
        pb.clearContents()
        guard pb.setString(text, forType: .string) else {
            return ActionResultDTO(ok: false, action: "paste", detail: "pasteboard_write_failed", app: nil, pid: nil, path: nil)
        }
        usleep(40_000)
        let keyRes = sendKey("cmd+v")
        usleep(180_000)
        if let saved {
            saved.restore(to: pb)
        }
        return ActionResultDTO(ok: keyRes.ok, action: "paste", detail: "bytes=\(text.utf8.count)", app: nil, pid: nil, path: nil)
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
}
