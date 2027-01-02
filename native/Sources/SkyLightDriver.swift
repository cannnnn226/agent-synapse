import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation

// MARK: - macOS SkyLight 私有 SPI 动态桥接（无抬窗后台焦点 + 进程定向事件投递）
// 仅在运行时通过 dlopen/dlsym 懒加载；若未来 macOS 变更符号签名，自动安全降级，不影响编译与启动。

enum SkyLightDriver {
    private typealias SLPSPostEventRecordToFn = @convention(c) (
        UnsafeMutableRawPointer,
        UnsafeMutablePointer<UInt8>
    ) -> CGError
    private typealias SLEventPostToPidFn = @convention(c) (pid_t, CGEvent) -> Void
    private typealias CGEventSetWindowLocationFn = @convention(c) (CGEvent, CGPoint) -> Void
    private typealias GetProcessForPIDFn = @convention(c) (
        pid_t,
        UnsafeMutableRawPointer
    ) -> OSStatus
    private typealias AXUIElementGetWindowFn = @convention(c) (
        AXUIElement,
        UnsafeMutablePointer<CGWindowID>
    ) -> AXError

    private static let skylightHandle: UnsafeMutableRawPointer? = dlopen(
        "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight",
        RTLD_LAZY
    )
    private static let appServicesHandle: UnsafeMutableRawPointer? = dlopen(
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
        RTLD_LAZY
    )
    private static let coreGraphicsHandle: UnsafeMutableRawPointer? = dlopen(
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
        RTLD_LAZY
    )

    private static let slpsPostEventRecordTo: SLPSPostEventRecordToFn? = {
        guard let h = skylightHandle, let sym = dlsym(h, "SLPSPostEventRecordTo") else { return nil }
        return unsafeBitCast(sym, to: SLPSPostEventRecordToFn.self)
    }()

    private static let slEventPostToPid: SLEventPostToPidFn? = {
        guard let h = skylightHandle, let sym = dlsym(h, "SLEventPostToPid") else { return nil }
        return unsafeBitCast(sym, to: SLEventPostToPidFn.self)
    }()

    private static let cgEventSetWindowLocation: CGEventSetWindowLocationFn? = {
        if let h = skylightHandle, let sym = dlsym(h, "CGEventSetWindowLocation") {
            return unsafeBitCast(sym, to: CGEventSetWindowLocationFn.self)
        }
        if let h = coreGraphicsHandle, let sym = dlsym(h, "CGEventSetWindowLocation") {
            return unsafeBitCast(sym, to: CGEventSetWindowLocationFn.self)
        }
        return nil
    }()

    private static let getProcessForPID: GetProcessForPIDFn? = {
        guard let h = appServicesHandle, let sym = dlsym(h, "GetProcessForPID") else { return nil }
        return unsafeBitCast(sym, to: GetProcessForPIDFn.self)
    }()

    private static let axUIElementGetWindow: AXUIElementGetWindowFn? = {
        guard let h = appServicesHandle, let sym = dlsym(h, "_AXUIElementGetWindow") else { return nil }
        return unsafeBitCast(sym, to: AXUIElementGetWindowFn.self)
    }()

    static var isAvailable: Bool {
        slpsPostEventRecordTo != nil
            && slEventPostToPid != nil
            && getProcessForPID != nil
            && axUIElementGetWindow != nil
    }

    static func windowID(of element: AXUIElement) -> CGWindowID? {
        guard let fn = axUIElementGetWindow else { return nil }
        var wid: CGWindowID = 0
        guard fn(element, &wid) == .success, wid != 0 else { return nil }
        return wid
    }

    static func frontWindowID(of pid: Int32) -> CGWindowID? {
        let appElem = AXUIElementCreateApplication(pid)
        var ref: CFTypeRef?
        if AXUIElementCopyAttributeValue(appElem, kAXFocusedWindowAttribute as CFString, &ref) == .success,
           let w = ref {
            return windowID(of: w as! AXUIElement)
        }
        if AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &ref) == .success,
           let wins = ref as? [AXUIElement],
           let first = wins.first {
            return windowID(of: first)
        }
        return nil
    }

    private static func makeRecord(windowID: CGWindowID, kind: UInt8) -> [UInt8] {
        var rec = [UInt8](repeating: 0, count: 0xf8)
        rec[0x04] = 0xf8
        rec[0x08] = kind
        var wid = windowID
        withUnsafeBytes(of: &wid) { raw in
            for i in 0..<4 { rec[0x3c + i] = raw[i] }
        }
        return rec
    }

    /// 仅向目标进程发送 NSEventTypeAppKitDefined (0x0D) ApplicationActivated / Deactivated，
    /// 翻转其内部 NSApp.isActive 状态而不改变 WindowServer 前台进程与窗口 Z-Order
    @discardableResult
    static func setAppActiveWithoutRaise(pid: Int32, windowID: CGWindowID, active: Bool) -> CGError {
        guard let getPSN = getProcessForPID, let postRec = slpsPostEventRecordTo else { return .failure }
        var psn: [UInt32] = [0, 0]
        let psnStatus = psn.withUnsafeMutableBytes { buf -> OSStatus in
            guard let base = buf.baseAddress else { return -1 }
            return getPSN(pid, base)
        }
        guard psnStatus == noErr else { return .failure }
        var rec = makeRecord(windowID: windowID, kind: 0x0D)
        rec[0x8A] = active ? 0x01 : 0x02
        return psn.withUnsafeMutableBytes { buf -> CGError in
            guard let base = buf.baseAddress else { return .failure }
            return postRec(base, &rec)
        }
    }

    /// 向目标进程依次发送 ApplicationActivated + makeKeyWindow 记录，使其在不抬窗、不切 Space 的前提下接受后台键鼠事件
    @discardableResult
    static func focusWindowWithoutRaise(pid: Int32, windowID: CGWindowID) -> (ok: Bool, detail: String) {
        guard let getPSN = getProcessForPID, let postRec = slpsPostEventRecordTo else {
            return (false, "missing_symbols")
        }
        var psn: [UInt32] = [0, 0]
        let psnStatus = psn.withUnsafeMutableBytes { buf -> OSStatus in
            guard let base = buf.baseAddress else { return -1 }
            return getPSN(pid, base)
        }
        guard psnStatus == noErr else { return (false, "psn_err=\(psnStatus)") }

        var actRec = makeRecord(windowID: windowID, kind: 0x0D)
        actRec[0x8A] = 0x01

        var bytes1 = makeRecord(windowID: windowID, kind: 0x01)
        bytes1[0x3a] = 0x10
        for i in 0x20..<0x30 { bytes1[i] = 0xFF }

        var bytes2 = bytes1
        bytes2[0x08] = 0x02

        return psn.withUnsafeMutableBytes { buf -> (Bool, String) in
            guard let base = buf.baseAddress else { return (false, "psn_buf_nil") }
            let eAct = postRec(base, &actRec)
            let err1 = postRec(base, &bytes1)
            let err2 = postRec(base, &bytes2)
            let ok = (eAct == .success && err1 == .success && err2 == .success)
            return (ok, "wid=\(windowID),eAct=\(eAct.rawValue),e1=\(err1.rawValue),e2=\(err2.rawValue)")
        }
    }

    /// 进程定向鼠标左键点击（带 (-1,-1) Chromium 激活预热点击 + 窗口局部坐标 + windowNumber 字段，不移动物理光标）
    @discardableResult
    static func postClickToPid(pid: Int32, windowID: CGWindowID, x: Double, y: Double, windowOrigin: CGPoint? = nil) -> Bool {
        guard let post = slEventPostToPid,
              let src = CGEventSource(stateID: .hidSystemState) else { return false }

        // 1. Chromium user-activation gate 预热点击 (-1, -1)
        let decoyPt = CGPoint(x: -1, y: -1)
        if let dDown = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: decoyPt, mouseButton: .left),
           let dUp = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: decoyPt, mouseButton: .left) {
            post(pid, dDown)
            usleep(10_000)
            post(pid, dUp)
            usleep(15_000)
        }

        // 2. 目标窗口局部坐标 + 屏幕坐标真实点击
        let pt = CGPoint(x: x, y: y)
        guard let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
              let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) else {
            return false
        }
        down.setIntegerValueField(.mouseEventClickState, value: 1)
        up.setIntegerValueField(.mouseEventClickState, value: 1)
        if let winField = CGEventField(rawValue: 91) {
            down.setIntegerValueField(winField, value: Int64(windowID))
            up.setIntegerValueField(winField, value: Int64(windowID))
        }
        if let handleField = CGEventField(rawValue: 92) {
            down.setIntegerValueField(handleField, value: Int64(windowID))
            up.setIntegerValueField(handleField, value: Int64(windowID))
        }
        if let setWinLoc = cgEventSetWindowLocation, let origin = windowOrigin {
            let localPt = CGPoint(x: x - origin.x, y: y - origin.y)
            setWinLoc(down, localPt)
            setWinLoc(up, localPt)
        }
        post(pid, down)
        usleep(25_000)
        post(pid, up)
        return true
    }

    /// 按 Swift Character（字素簇）边界切分 UTF-16 块，绝不截断 UTF-16 代理对（表情/扩展汉字）或组合字符
    static func splitSafeUTF16Chunks(_ text: String, maxUTF16Units: Int = 16) -> [String] {
        guard !text.isEmpty else { return [] }
        let limit = max(1, maxUTF16Units)
        var chunks: [String] = []
        var current = ""
        var currentUnits = 0
        for ch in text {
            let units = ch.utf16.count
            if !current.isEmpty && currentUnits + units > limit {
                chunks.append(current)
                current = String(ch)
                currentUnits = units
            } else {
                current.append(ch)
                currentUnits += units
            }
        }
        if !current.isEmpty {
            chunks.append(current)
        }
        return chunks
    }

    /// 将任意多行文本切分为安全的键入步骤序列：
    /// 统一换行符为 "\n"，仅将 "\n" 作为独立步骤（由 Shift+Return 投递，绝不塞进 Unicode 事件），
    /// 每行正文按字素簇边界切分为 <= maxUTF16Units（默认 16，低于 macOS 20 单元硬上限）的安全块。
    static func buildTypingSteps(_ text: String, maxUTF16Units: Int = 16) -> [String] {
        let normalized = text.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
        let lines = normalized.components(separatedBy: "\n")
        var steps: [String] = []
        steps.reserveCapacity(lines.count * 2)
        for (lineIdx, line) in lines.enumerated() {
            if lineIdx > 0 {
                steps.append("\n")
            }
            for chunk in splitSafeUTF16Chunks(line, maxUTF16Units: maxUTF16Units) {
                steps.append(chunk)
            }
        }
        return steps
    }

    /// 向目标进程定向发送单个安全 Unicode 块（显式清零修饰键，避免用户并发按 Cmd/Shift 污染；仅在 keyDown 设置 Unicode）
    @discardableResult
    static func typeChunkToPid(pid: Int32, chunk: String, beforePost: () -> Bool = { true }) -> Bool {
        guard !chunk.isEmpty else { return true }
        guard !chunk.contains("\n") && !chunk.contains("\r") else { return false }
        guard let post = slEventPostToPid,
              let src = CGEventSource(stateID: .hidSystemState) else { return false }
        let utf16 = Array(chunk.utf16)
        guard let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
              let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) else {
            return false
        }
        down.flags = []
        up.flags = []
        utf16.withUnsafeBufferPointer { buf in
            down.keyboardSetUnicodeString(stringLength: buf.count, unicodeString: buf.baseAddress)
        }
        guard beforePost() else { return false }
        post(pid, down)
        usleep(10_000)
        post(pid, up)
        usleep(14_000)
        return true
    }

    /// 向目标进程定向发送 Shift+Return 换行（绝不中途触发提交；留出 30ms 给 ProseMirror/Lexical 完成分段 DOM 同步）
    @discardableResult
    static func sendShiftReturnToPid(pid: Int32, beforePost: () -> Bool = { true }) -> Bool {
        let ok = postKeyToPid(pid: pid, keyCode: 36, flags: .maskShift, beforePost: beforePost)
        if ok {
            usleep(30_000)
        }
        return ok
    }

    /// 进程定向无剪贴板长文本/多行 Unicode 键入（支持任意长度、多行 Shift+Return、中文与表情，全程不触碰系统剪贴板、不移动光标）
    @discardableResult
    static func typeUnicodeToPid(pid: Int32, text: String) -> Bool {
        for step in buildTypingSteps(text, maxUTF16Units: 16) {
            if step == "\n" {
                guard sendShiftReturnToPid(pid: pid) else { return false }
            } else {
                guard typeChunkToPid(pid: pid, chunk: step) else { return false }
            }
        }
        return true
    }

    /// 进程定向按键（支持组合修饰键，如 Return / Cmd+A / Delete）
    @discardableResult
    static func postKeyToPid(pid: Int32, keyCode: CGKeyCode, flags: CGEventFlags = [], beforePost: () -> Bool = { true }) -> Bool {
        guard let post = slEventPostToPid,
              let src = CGEventSource(stateID: .hidSystemState),
              let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true),
              let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false) else {
            return false
        }
        down.flags = flags
        up.flags = flags
        guard beforePost() else { return false }
        post(pid, down)
        usleep(20_000)
        post(pid, up)
        return true
    }
}
