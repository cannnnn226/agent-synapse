#!/usr/bin/env python3
"""在内存 AX 树和事件记录器中运行生产决策、分块、键入及粘贴逻辑。

只替换操作系统边界和等待，不连接 AppKit、窗口服务、剪贴板或真实 Agent。
检查实际输入与提交次数，输入框清空仅属传输证据。
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AXTREE_SRC = ROOT / "native/Sources/AXTree.swift"
SKYLIGHT_SRC = ROOT / "native/Sources/SkyLightDriver.swift"
DESKTOP_SRC = ROOT / "native/Sources/DesktopActor.swift"
DELIVERY_CASES = ROOT / "tests/native_delivery_cases.swift"

STUB_SWIFT = r'''
import Foundation

// MARK: - 内存可控 AX / SkyLight / DesktopActor 桩件（零真实桌面/剪贴板操作）

typealias CFString = String
typealias CFTypeRef = Any
typealias CGWindowID = UInt32
typealias CGKeyCode = UInt16
let kCFBooleanTrue: Any = NSNumber(value: true)
let kCFBooleanFalse: Any = NSNumber(value: false)

let kAXWindowsAttribute = "AXWindows"
let kAXMinimizedAttribute = "AXMinimized"
let kAXTitleAttribute = "AXTitle"
let kAXRoleAttribute = "AXRole"
let kAXSubroleAttribute = "AXSubrole"
let kAXDescriptionAttribute = "AXDescription"
let kAXValueAttribute = "AXValue"
let kAXFocusedAttribute = "AXFocused"
let kAXEnabledAttribute = "AXEnabled"
let kAXChildrenAttribute = "AXChildren"
let kAXParentAttribute = "AXParent"
let kAXSelectedAttribute = "AXSelected"
let kAXPositionAttribute = "AXPosition"
let kAXSizeAttribute = "AXSize"
let kAXFocusedUIElementAttribute = "AXFocusedUIElement"
let kAXPressAction = "AXPress"
let kAXRaiseAction = "AXRaise"

enum AXError: Int32 {
    case success = 0
    case failure = -25200
    case noValue = -25212
}

@discardableResult
func AXUIElementSetMessagingTimeout(_ elem: AXUIElement, _ timeoutInSeconds: Float) -> AXError {
    .success
}

struct CGPoint { var x: Double; var y: Double }
struct CGSize { var width: Double; var height: Double }
struct RectDTO: Encodable { var x: Double; var y: Double; var width: Double; var height: Double }

struct ActionResultDTO: Encodable {
    let ok: Bool
    let action: String
    let detail: String?
    let app: String?
    let pid: Int32?
    let path: String?
    var readbackFailure: AXTreeReader.ReadbackFailure? = nil
}

struct InputSummaryDTO: Encodable {
    let role: String
    let title: String?
    let placeholder: String?
    let length: Int
    let preview: String
    let focused: Bool
    let frame: RectDTO?
}

struct DraftCheckDTO: Encodable {
    let ok: Bool
    let app: String
    let pid: Int32
    let focusedRole: String?
    let textAreasFound: Int
    let nonEmptyInputs: [InputSummaryDTO]
    let allEmpty: Bool
}

struct AXNodeDTO: Encodable {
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

struct CGEventFlags: OptionSet {
    let rawValue: UInt64
    static let maskControl = CGEventFlags(rawValue: 1 << 18)
    static let maskAlternate = CGEventFlags(rawValue: 1 << 19)
    static let maskShift = CGEventFlags(rawValue: 1 << 17)
    static let maskCommand = CGEventFlags(rawValue: 1 << 20)
}

enum AXValueType { case cgPoint, cgSize, cfRange }
final class AXValue {
    let point: CGPoint?
    let size: CGSize?
    let range: CFRange?
    init(point: CGPoint) { self.point = point; self.size = nil; self.range = nil }
    init(size: CGSize) { self.point = nil; self.size = size; self.range = nil }
    init(range: CFRange) { self.point = nil; self.size = nil; self.range = range }
}
func AXValueCreate(_ type: AXValueType, _ ptr: UnsafeRawPointer) -> AXValue? {
    if type == .cfRange { return AXValue(range: ptr.assumingMemoryBound(to: CFRange.self).pointee) }
    if type == .cgPoint { return AXValue(point: ptr.assumingMemoryBound(to: CGPoint.self).pointee) }
    if type == .cgSize { return AXValue(size: ptr.assumingMemoryBound(to: CGSize.self).pointee) }
    return nil
}
func AXValueGetValue(_ val: AXValue, _ type: AXValueType, _ ptr: UnsafeMutableRawPointer) -> Bool {
    if type == .cgPoint, let p = val.point { ptr.assumingMemoryBound(to: CGPoint.self).pointee = p; return true }
    if type == .cgSize, let s = val.size { ptr.assumingMemoryBound(to: CGSize.self).pointee = s; return true }
    if type == .cfRange, let r = val.range { ptr.assumingMemoryBound(to: CFRange.self).pointee = r; return true }
    return false
}

final class AXUIElement {
    var role: String
    var subrole: String? = nil
    var roleDescription: String? = nil
    var title: String?
    var desc: String?
    var value: String?
    var valueUnreadable = false
    var valueSettable: Bool? = true
    var selectedText: String? = nil
    var selectedTextUnreadable = false
    var onReadRange: ((CFRange) -> String?)?
    var selectedRange: CFRange? = nil
    var selectedRangeSettable: Bool? = false
    var numberOfCharacters: Int? = nil
    var focusedQueryFails = false
    var focusedElementHasNoValue = false
    var onSetSelectedRange: ((CFRange) -> Void)?
    var domClasses: [String]? = nil
    var domIdentifier: String? = nil
    var focusedElement: AXUIElement?
    var focused = false
    var enabled = true
    var selected = false
    var minimized = false
    var frame: RectDTO
    weak var parent: AXUIElement?
    var children: [AXUIElement] = []
    var windows: [AXUIElement] = []
    var onSetValue: ((String) -> Void)?
    var onPress: (() -> AXError)?

    init(role: String, title: String? = nil, desc: String? = nil, value: String? = "", frame: RectDTO = RectDTO(x: 0, y: 0, width: 1000, height: 800)) {
        self.role = role
        self.title = title
        self.desc = desc
        self.value = value
        self.frame = frame
    }
    func add(_ child: AXUIElement) {
        child.parent = self
        children.append(child)
    }
}

final class SimEnv {
    static var currentApp: AXUIElement = AXUIElement(role: "AXApplication")
    static var axWrites = 0
    static var axFocusSetCount = 0
    static var pressCount = 0
    static var clickCount = 0
    static var skyClickCount = 0
    static var raiseCount = 0
    static var pidChunkCount = 0
    static var pidReturnCount = 0
    static var selectCount = 0
    static var pidDeleteCount = 0
    static var skylightPasteCount = 0
    static var skylightChunkCount = 0
    static var skylightShiftReturnCount = 0
    static var skylightReturnCount = 0
    static var focusCalls = 0
    static var clipboardReads = 0
    static var clipboardWrites = 0
    static var pasteboardText = ""
    static var pidAvailable = true
    static var skyFocused = false
    static var unreadableReads = 0
    static var hidKeyCount: UInt32 = 0
    static var hidClickCount: UInt32 = 0
    static var idleSeconds: Double = 10.0
    static var runningAppHidden = false
    static var onSkyClick: ((Double, Double) -> Bool)?
    static var pasteCount = 0
    static var flashReturnCount = 0
    static var eventLog = [String]()
    static var onPaste: ((String) -> Void)?
    static var onPidReturn: (() -> Void)?
    static var onFlashReturn: (() -> Void)?
    static var onSleep: ((UInt32) -> Void)?
    static var onKeyCreated: ((CGKeyCode) -> Void)?
    static var onRole: ((AXUIElement) -> Void)?
    static var onClick: ((Double, Double) -> Void)?
    static var onPidChunk: ((String) -> Void)?
    static var onSkylightPaste: ((String) -> Void)?
    static var onSkylightChunk: ((String) -> Void)?
    static var onSkylightShiftReturn: (() -> Void)?
    static var onSkylightReturn: (() -> Void)?
    static var onSelect: (() -> Void)?
    static var onDelete: (() -> Void)?
    static var onReadValue: ((AXUIElement) -> String?)?

    static func reset(_ app: AXUIElement) {
        currentApp = app
        for win in app.windows {
            while win.children.count < 5 { win.add(AXUIElement(role: "AXGroup")) }
        }
        NSWorkspace.shared.frontmostApplication = NSRunningApplication()
        SkyLightDriver.isAvailable = true
        pidAvailable = true
        skyFocused = false
        unreadableReads = 0
        hidKeyCount = 0
        hidClickCount = 0
        idleSeconds = 10.0
        runningAppHidden = false
        onSkyClick = nil
        pasteCount = 0
        flashReturnCount = 0
        eventLog = []
        onPaste = nil
        onPidReturn = nil
        onFlashReturn = nil
        onSleep = nil
        onKeyCreated = nil
        onRole = nil
        onClick = nil
        axWrites = 0
        axFocusSetCount = 0
        pressCount = 0
        clickCount = 0
        skyClickCount = 0
        raiseCount = 0
        pidChunkCount = 0
        pidReturnCount = 0
        selectCount = 0
        pidDeleteCount = 0
        skylightPasteCount = 0
        skylightChunkCount = 0
        skylightShiftReturnCount = 0
        skylightReturnCount = 0
        focusCalls = 0
        clipboardReads = 0
        clipboardWrites = 0
        pasteboardText = "USER_ORIGINAL_CLIPBOARD"
        onPidChunk = nil
        onSkylightPaste = nil
        onSkylightChunk = nil
        onSkylightShiftReturn = nil
        onSkylightReturn = nil
        onSelect = nil
        onDelete = nil
        onReadValue = nil
    }
}

// 每条通道独立配置可用能力，不靠「已经发键但没有回显」来进入下一通道。
enum InputRoute { case ax, pid, sky, flash }
func configure(_ route: InputRoute, _ input: AXUIElement) {
    input.valueSettable = route == .ax ? true : nil
    SimEnv.pidAvailable = route == .pid || route == .ax
    SkyLightDriver.isAvailable = route != .flash
}

func AXUIElementCreateApplication(_ pid: Int32) -> AXUIElement { SimEnv.currentApp }
func AXUIElementCopyAttributeValue(_ elem: AXUIElement, _ attr: String, _ out: UnsafeMutablePointer<CFTypeRef?>) -> AXError {
    switch attr {
    case kAXWindowsAttribute: out.pointee = elem.windows as AnyObject; return .success
    case kAXFocusedUIElementAttribute:
        if elem.focusedQueryFails { return .failure }
        if elem.focusedElementHasNoValue { return .noValue }
        guard let focused = elem.focusedElement else { return .failure }
        out.pointee = focused
        return .success
    case "AXSelectedText":
        if elem.selectedTextUnreadable { return .failure }
        if elem.selectedText == nil && elem.onReadRange != nil { return .noValue }
        if let st = elem.selectedText { out.pointee = st as AnyObject; return .success }
        return .failure
    case "AXSelectedTextRange":
        if let r = elem.selectedRange { out.pointee = AXValue(range: r); return .success }
        return .failure
    case "AXNumberOfCharacters":
        if let nc = elem.numberOfCharacters { out.pointee = NSNumber(value: nc); return .success }
        return .failure
    case "AXEditable": out.pointee = NSNumber(value: elem.role == "AXTextArea" || elem.role == "AXTextField"); return .success
    case kAXRoleAttribute: SimEnv.onRole?(elem); out.pointee = elem.role as AnyObject; return .success
    case kAXSubroleAttribute: if let s = elem.subrole { out.pointee = s as AnyObject; return .success }; return .failure
    case kAXRoleDescriptionAttribute: if let rd = elem.roleDescription { out.pointee = rd as AnyObject; return .success }; return .failure
    case kAXTitleAttribute: if let t = elem.title { out.pointee = t as AnyObject; return .success }; return .failure
    case kAXDescriptionAttribute: if let d = elem.desc { out.pointee = d as AnyObject; return .success }; return .failure
    case kAXValueAttribute:
        if elem.valueUnreadable { SimEnv.unreadableReads += 1; return .failure }
        if let hook = SimEnv.onReadValue, let v = hook(elem) {
            out.pointee = v as AnyObject
            return .success
        }
        if let v = elem.value { out.pointee = v as AnyObject; return .success }
        return .failure
    case kAXFocusedAttribute: out.pointee = NSNumber(value: elem.focused); return .success
    case kAXEnabledAttribute: out.pointee = NSNumber(value: elem.enabled); return .success
    case kAXSelectedAttribute: out.pointee = NSNumber(value: elem.selected); return .success
    case kAXMinimizedAttribute: out.pointee = NSNumber(value: elem.minimized); return .success
    case kAXChildrenAttribute: out.pointee = elem.children as AnyObject; return .success
    case kAXParentAttribute: if let p = elem.parent { out.pointee = p; return .success }; return .failure
    case kAXPositionAttribute: out.pointee = AXValue(point: CGPoint(x: elem.frame.x, y: elem.frame.y)); return .success
    case kAXSizeAttribute: out.pointee = AXValue(size: CGSize(width: elem.frame.width, height: elem.frame.height)); return .success
    case "AXDOMClassList":
        if let cls = elem.domClasses { out.pointee = cls as AnyObject; return .success }
        return .failure
    case "AXDOMIdentifier":
        if let domId = elem.domIdentifier { out.pointee = domId as AnyObject; return .success }
        return .failure
    default: return .failure
    }
}

func AXUIElementCopyParameterizedAttributeValue(_ elem: AXUIElement, _ attr: String, _ param: AXValue,
                                               _ out: UnsafeMutablePointer<CFTypeRef?>) -> AXError {
    guard attr == "AXStringForRange", let r = param.range, let s = elem.onReadRange?(r) else { return .failure }
    out.pointee = s as AnyObject
    return .success
}

func AXUIElementSetAttributeValue(_ elem: AXUIElement, _ attr: String, _ value: CFTypeRef) -> AXError {
    if attr == kAXValueAttribute, let s = value as? String {
        guard elem.valueSettable == true else { return .failure }
        SimEnv.axWrites += 1
        if let cb = elem.onSetValue { cb(s) } else { elem.value = s }
        return .success
    }
    if attr == kAXFocusedAttribute { SimEnv.axFocusSetCount += 1; elem.focused = true; return .success }
    if attr == "AXSelectedTextRange", let axv = value as? AXValue, let r = axv.range {
        guard elem.selectedRangeSettable == true else { return .failure }
        elem.selectedRange = r
        elem.onSetSelectedRange?(r)
        return .success
    }
    if attr == kAXMinimizedAttribute, let num = value as? NSNumber { elem.minimized = num.boolValue; return .success }
    return .success
}

func AXUIElementPerformAction(_ elem: AXUIElement, _ action: String) -> AXError {
    if action == kAXPressAction {
        SimEnv.pressCount += 1
        return elem.onPress?() ?? .success
    }
    if action == kAXRaiseAction {
        SimEnv.raiseCount += 1
        return .success
    }
    return .success
}

func _simSleep(_ usec: UInt32) { SimEnv.onSleep?(usec) }

func CFEqual(_ a: AXUIElement, _ b: AXUIElement) -> Bool { a === b }

final class NSPasteboard {
    static let general = NSPasteboard()
    enum PasteboardType { case string }
    var changeCount = 0
    func clearContents() { SimEnv.clipboardWrites += 1; changeCount += 1; SimEnv.pasteboardText = "" }
    @discardableResult func setString(_ s: String, forType: PasteboardType) -> Bool { SimEnv.clipboardWrites += 1; changeCount += 1; SimEnv.pasteboardText = s; return true }
}
struct ClipboardSnapshot {
    let saved: String
    static func capture(from pb: NSPasteboard) -> ClipboardSnapshot { SimEnv.clipboardReads += 1; return ClipboardSnapshot(saved: SimEnv.pasteboardText) }
    func restore(to pb: NSPasteboard) { SimEnv.clipboardWrites += 1; SimEnv.pasteboardText = saved }
}

final class NSRunningApplication {
    let processIdentifier: Int32
    var isHidden: Bool { SimEnv.runningAppHidden }
    init(_ pid: Int32 = 999) { processIdentifier = pid }
    convenience init?(processIdentifier: Int32) { self.init(processIdentifier) }
    let localizedName: String? = "OtherApp"
    func activate(options: [Int] = []) -> Bool { SimEnv.focusCalls += 1; NSWorkspace.shared.frontmostApplication = self; return true }
    @discardableResult func unhide() -> Bool { SimEnv.runningAppHidden = false; return true }
}
final class NSWorkspace {
    static let shared = NSWorkspace()
    var frontmostApplication: NSRunningApplication? = NSRunningApplication()
}
extension Int { static let activateIgnoringOtherApps = 1 }

enum WindowInspector {
    static func resolveApp(name: String?, pid: Int32?) -> NSRunningApplication? { nil }
}


extension CGPoint { static var zero: CGPoint { CGPoint(x: 0, y: 0) } }
extension CGSize { static var zero: CGSize { CGSize(width: 0, height: 0) } }
struct CGRect { let origin: CGPoint; let size: CGSize }
extension RectDTO {
    init(_ r: CGRect) { self.init(x: r.origin.x, y: r.origin.y, width: r.size.width, height: r.size.height) }
}
let kAXRoleDescriptionAttribute = "AXRoleDescription"
func AXUIElementIsAttributeSettable(_ elem: AXUIElement, _ key: String, _ value: inout DarwinBoolean) -> AXError {
    if key == "AXSelectedTextRange" {
        guard let writable = elem.selectedRangeSettable else { return .failure }
        value = DarwinBoolean(writable)
        return .success
    }
    guard let writable = elem.valueSettable else { return .failure }
    value = DarwinBoolean(writable)
    return .success
}

enum SimState { case hidSystemState }
enum SimEventType { case keyDown, leftMouseDown }
struct CGEventSource {
    init?(stateID: SimState) {
        if !SimEnv.pidAvailable && !SimEnv.skyFocused && SimEnv.focusCalls == 0 { return nil }
    }
    static func counterForEventType(_ stateID: SimState, eventType: SimEventType) -> UInt32 {
        eventType == .keyDown ? SimEnv.hidKeyCount : SimEnv.hidClickCount
    }
    static func secondsSinceLastEventType(_ stateID: SimState, eventType: SimEventType) -> Double {
        SimEnv.idleSeconds
    }
}
enum MockTap { case cghidEventTap }
final class CGEvent {
    var flags: CGEventFlags = [.maskCommand, .maskShift]
    var units = [UInt16]()
    let key: CGKeyCode
    let isDown: Bool

    init?(keyboardEventSource: CGEventSource, virtualKey: CGKeyCode, keyDown: Bool) {
        self.key = virtualKey
        self.isDown = keyDown
        if keyDown { SimEnv.onKeyCreated?(key) }
    }

    func keyboardSetUnicodeString(stringLength: Int, unicodeString: UnsafePointer<UInt16>?) {
        units = Array(UnsafeBufferPointer(start: unicodeString, count: stringLength))
    }

    func postToPid(_ pid: Int32) { record(pid, sky: false) }

    func record(_ pid: Int32, sky: Bool) {
        precondition(pid == 1)
        let route = sky ? "sky" : "pid"
        if !isDown {
            precondition(units.isEmpty)
            SimEnv.eventLog.append("\(route):up:\(key)")
            return
        }
        if !units.isEmpty {
            let chunk = String(decoding: units, as: UTF16.self)
            precondition(flags.isEmpty && chunk.utf16.elementsEqual(units))
            SimEnv.eventLog.append("\(route):text:\(units.count)")
            if sky {
                SimEnv.skylightChunkCount += 1
                SimEnv.onSkylightChunk?(chunk)
            } else {
                SimEnv.pidChunkCount += 1
                SimEnv.onPidChunk?(chunk)
            }
        } else if key == 36 && flags == .maskShift && sky {
            SimEnv.eventLog.append("sky:shift")
            SimEnv.skylightShiftReturnCount += 1
            SimEnv.onSkylightShiftReturn?()
        } else if key == 36 && flags.isEmpty {
            SimEnv.eventLog.append("\(route):return")
            if sky {
                SimEnv.skylightReturnCount += 1
                SimEnv.onSkylightReturn?()
            } else {
                SimEnv.pidReturnCount += 1
                SimEnv.onPidReturn?()
            }
        } else if [51,117].contains(key) && flags.isEmpty {
            SimEnv.eventLog.append("\(route):delete")
            SimEnv.pidDeleteCount += 1
            SimEnv.onDelete?()
        } else if key == 0 && flags == .maskCommand {
            SimEnv.eventLog.append("\(route):select")
            SimEnv.selectCount += 1
            SimEnv.onSelect?()
        } else if key == 9 && flags == .maskCommand && sky {
            SimEnv.skylightPasteCount += 1
            SimEnv.onSkylightPaste?(SimEnv.pasteboardText)
        } else { preconditionFailure("unexpected directed key") }
    }

    func post(tap: MockTap) {
        guard isDown else { return }
        if key == 9 && flags == .maskCommand {
            SimEnv.eventLog.append("flash:paste")
            SimEnv.pasteCount += 1
            SimEnv.onPaste?(SimEnv.pasteboardText)
        } else if key == 36 && flags.isEmpty {
            SimEnv.eventLog.append("flash:return")
            SimEnv.flashReturnCount += 1
            SimEnv.onFlashReturn?()
        } else { preconditionFailure("unexpected global key") }
    }
}

__PROD_KEYS__
enum DesktopActor {
    static func focus(appName: String?, pid: Int32?, titleContains: String?) -> ActionResultDTO {
        SimEnv.focusCalls += 1
        let resolvedPid = pid ?? 1
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(resolvedPid)
        return ActionResultDTO(ok: true, action: "focus", detail: nil, app: appName, pid: resolvedPid, path: nil)
    }
    static func click(x: Double, y: Double, right: Bool, doubleClick: Bool) -> ActionResultDTO {
        SimEnv.focusCalls += 1
        SimEnv.clickCount += 1
        SimEnv.onClick?(x, y)
        return ActionResultDTO(ok: true, action: "click", detail: nil, app: nil, pid: nil, path: nil)
    }
    __PROD_DESKTOP__
}

enum SkyLightDriver {
    static var isAvailable = true
    static func windowID(of element: AXUIElement) -> CGWindowID? { 42 }
    static func frontWindowID(of pid: Int32) -> CGWindowID? { 99 }
    static func setAppActiveWithoutRaise(pid: Int32, windowID: CGWindowID, active: Bool) -> Int32 { 0 }
    static func focusWindowWithoutRaise(pid: Int32, windowID: CGWindowID) -> (ok: Bool, detail: String) {
        SimEnv.skyFocused = pid == 1
        return (true, "ok")
    }
    static func postClickToPid(pid: Int32, windowID: CGWindowID, x: Double, y: Double, windowOrigin: CGPoint?) -> Bool {
        SimEnv.skyClickCount += 1
        if let hook = SimEnv.onSkyClick { return hook(x, y) }
        return true
    }
    static let slEventPostToPid: ((Int32,CGEvent) -> Void)? = { pid, event in event.record(pid, sky: true) }
    __PROD_SKYLIGHT__
'''

TESTS_MAIN = r'''
var failed = 0
var total = 0
func expect(_ name: String, _ cond: Bool, _ msg: String = "") {
    total += 1
    if cond {
        print("[PASS] \(name)")
    } else {
        print("[FAIL] \(name): \(msg)")
        failed += 1
    }
}

let text340 = String(repeating: "中", count: 340)

// 1. 嵌套草稿拦截（顶层 AXTextArea 仅 "\n"，子节点 AXGroup->AXStaticText 含 340 字）
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "\n", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    let grp = AXUIElement(role: "AXGroup")
    let st = AXUIElement(role: "AXStaticText", value: text340)
    grp.add(st); ta.add(grp); win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    let draft = AXTreeReader.checkDrafts(appName: "Antigravity", pid: 1, windowTitle: "Alpha")
    let sendRes = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "new", allowFlash: false)
    expect("nested_draft_blocked",
           !draft.allEmpty && draft.nonEmptyInputs.first?.length == 340
           && !sendRes.ok && sendRes.detail == "preflight_draft_not_empty"
           && SimEnv.axWrites == 0 && SimEnv.pressCount == 0 && SimEnv.focusCalls == 0,
           "draft.allEmpty=\(draft.allEmpty) detail=\(sendRes.detail ?? "")")
}

// 2. 嵌套只写校验（noSubmit=true：SkyLight 无剪贴板分块写入子节点 AXStaticText 后读回 340 字并校验清理；零提交）
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "\n", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    let grp = AXUIElement(role: "AXGroup")
    let st = AXUIElement(role: "AXStaticText", value: "")
    grp.add(st); ta.add(grp); win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    SimEnv.onSkylightChunk = { chunk in st.value = (st.value ?? "") + chunk }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text340, allowFlash: false, noSubmit: true)
    expect("nested_child_write_no_double_submit",
           !res.ok && res.detail == "write_unverified_cleanup"
           && SimEnv.skylightPasteCount == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0
           && st.value == text340 && SimEnv.skylightReturnCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(res.detail ?? "") paste=\(SimEnv.skylightPasteCount) cbR=\(SimEnv.clipboardReads) cbW=\(SimEnv.clipboardWrites) ret=\(SimEnv.skylightReturnCount)")
}

// 3. 未指定 --window 且存在多窗同名会话 -> ambiguous_window_title，零写入零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let w1 = AXUIElement(role: "AXWindow", title: "Alpha - B")
    let w2 = AXUIElement(role: "AXWindow", title: "Alpha - A")
    app.windows = [w1, w2]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "Alpha", text: "hi", allowFlash: false)
    expect("ambiguous_window_blocked",
           !res.ok && res.detail == "ambiguous_window_title" && SimEnv.axWrites == 0 && SimEnv.focusCalls == 0,
           "detail=\(res.detail ?? "")")
}

// 4. 泛化标题窗口（ZCode）裸非侧栏项且未选中 -> preflight_session_not_matched，零按压、零聚焦、零写入零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ZCode")
    let row = AXUIElement(role: "AXLink", title: "Alpha", value: "", frame: RectDTO(x: 20, y: 200, width: 200, height: 32))
    row.selected = false
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(row); win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Alpha", text: "hi", allowFlash: false)
    expect("stale_generic_sidebar_blocked",
           !res.ok && res.detail == "preflight_session_not_matched"
           && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0
           && SimEnv.axWrites == 0 && SimEnv.focusCalls == 0,
           "detail=\(res.detail ?? "") press=\(SimEnv.pressCount) axFocus=\(SimEnv.axFocusSetCount)")
}

// 5. 默认工作态下 AXPress 失败绝不回落补发 Return（防双重发送），返回 submit_unconfirmed
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let btn = AXUIElement(role: "AXButton", title: "Send", value: "", frame: RectDTO(x: 960, y: 710, width: 40, height: 30))
    btn.onPress = { .failure }
    win.add(ta); win.add(btn); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false)
    expect("axpress_failure_no_fallback_return",
           !res.ok && res.detail == "submit_unconfirmed" && SimEnv.pressCount == 1 && SimEnv.pidReturnCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(res.detail ?? "") press=\(SimEnv.pressCount) ret=\(SimEnv.pidReturnCount)")
}

// 6. 默认工作态下提交后输入框不可读绝不误报 ok=true，返回 submit_unconfirmed 等待外层权威日志核验
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let btn = AXUIElement(role: "AXButton", title: "Send", value: "", frame: RectDTO(x: 960, y: 710, width: 40, height: 30))
    btn.onPress = { ta.valueUnreadable = true; return .success }
    win.add(ta); win.add(btn); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false)
    expect("post_submit_unreadable_not_woken",
           !res.ok && res.detail == "submit_unconfirmed" && SimEnv.pressCount == 1 && SimEnv.pidReturnCount == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "")")
}

// 7. 571 字被截断为 495 字（noSubmit 写校验）-> text_truncated_or_mismatch，零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let btn = AXUIElement(role: "AXButton", title: "Send", value: "", frame: RectDTO(x: 960, y: 710, width: 40, height: 30))
    ta.onSetValue = { s in ta.value = String(s.prefix(495)) }
    win.add(ta); win.add(btn); app.windows = [win]
    SimEnv.reset(app)
    let text571 = String(repeating: "测", count: 571)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text571, allowFlash: false, noSubmit: true)
    expect("truncation_571_to_495_blocked",
           !res.ok && res.detail == "text_truncated_or_mismatch" && SimEnv.pressCount == 0 && SimEnv.pidReturnCount == 0 && SimEnv.skylightReturnCount == 0,
           "detail=\(res.detail ?? "")")
}

// 8. 真实 714+ Swift 字符多行中文+表情无剪贴板后台写入（noSubmit 预检清理）：换行走 Shift+Return 绝不中途提交，写后完整核验并清理，剪贴板 0 读写
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    let grp = AXUIElement(role: "AXGroup")
    let st = AXUIElement(role: "AXStaticText", value: "")
    grp.add(st); ta.add(grp); win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let multiline750 = (0..<32).map { "第\($0)行🚀多行中文与表情测试👨‍👩‍👧‍👦完整长文边界核验" }.joined(separator: "\n")
    SimEnv.onSkylightChunk = { chunk in st.value = (st.value ?? "") + chunk }
    SimEnv.onSkylightShiftReturn = { st.value = (st.value ?? "") + "\n" }
    var verifiedText = ""
    SimEnv.onDelete = { verifiedText = st.value ?? ""; st.value = "" }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: multiline750, allowFlash: false, noSubmit: true)
    expect("no_clipboard_long_multiline_cjk_emoji_714_verified",
           multiline750.count >= 714 && verifiedText.utf8.elementsEqual(multiline750.utf8)
           && res.ok && (res.detail ?? "").hasPrefix("skylight_no_submit_verified:")
           && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0
           && SimEnv.pasteboardText == "USER_ORIGINAL_CLIPBOARD"
           && SimEnv.skylightPasteCount == 0
           && SimEnv.skylightShiftReturnCount == 31
           && SimEnv.skylightReturnCount == 0
           && SimEnv.focusCalls == 0,
           "len=\(multiline750.count) ok=\(res.ok) detail=\(res.detail ?? "") cbR=\(SimEnv.clipboardReads) cbW=\(SimEnv.clipboardWrites) shiftRet=\(SimEnv.skylightShiftReturnCount) ret=\(SimEnv.skylightReturnCount)")
}

// 9. 现场反例 75c6f838 还原（noSubmit 写校验）：65 UTF-16 单元覆盖模型 -> 第 2 块即早停返回 chunk_overwrite_detected
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    let grp = AXUIElement(role: "AXGroup")
    let st = AXUIElement(role: "AXStaticText", value: "")
    grp.add(st); ta.add(grp); win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let text65 = "R4 立即执行 tmp/synapse-3b1d541/r4.txt。三项一次做完，自己查漏修完再报。只交调研或测试全绿不予验收。"
    SimEnv.onSkylightChunk = { chunk in st.value = chunk }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text65, allowFlash: false, noSubmit: true)
    expect("field_bug_65_utf16_16n_plus_1_chunk_overwrite_blocked",
           text65.utf16.count == 65
           && !res.ok && res.detail == "chunk_overwrite_detected"
           && SimEnv.skylightChunkCount == 2
           && SimEnv.skylightReturnCount == 0 && SimEnv.pressCount == 0 && SimEnv.pidReturnCount == 0
           && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0
           && !(st.value ?? "").isEmpty,
           "utf16=\(text65.utf16.count) detail=\(res.detail ?? "") chunks=\(SimEnv.skylightChunkCount) ret=\(SimEnv.skylightReturnCount)")
}

// 10. 异步回读延迟收敛（noSubmit 写校验）：前两次读空/半截，第 3 次完整 -> 正常收敛并清理
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let text81 = String(repeating: "测", count: 81)
    var written = ""
    var readsAfterWrite = 0
    var cleaned = false
    var actual = ""
    SimEnv.onSkylightChunk = { chunk in written += chunk }
    SimEnv.onDelete = { actual = written; cleaned = true; written = "" }
    SimEnv.onReadValue = { elem in
        guard elem === ta else { return nil }
        if cleaned { return "" }
        if written.count < text81.count { return "" }
        readsAfterWrite += 1
        if readsAfterWrite == 1 { return "" }
        if readsAfterWrite == 2 { return String(written.prefix(40)) }
        return written
    }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text81, allowFlash: false, noSubmit: true)
    expect("async_readback_lag_settles_and_verifies",
           res.ok && (res.detail ?? "").hasPrefix("skylight_no_submit_verified:")
           && actual == text81 && readsAfterWrite >= 3 && SimEnv.skylightReturnCount == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "") ret=\(SimEnv.skylightReturnCount)")
}

// 11. 16n / 16n+1 与多字节表情跨块边界：真实生产 splitSafeUTF16Chunks 逐 UTF-16 校验高低代理配对
do {
    func validUTF16Surrogates(_ s: String) -> Bool {
        let u = Array(s.utf16)
        var i = 0
        while i < u.count {
            let c = u[i]
            if c >= 0xD800 && c <= 0xDBFF {
                guard i + 1 < u.count && u[i + 1] >= 0xDC00 && u[i + 1] <= 0xDFFF else { return false }
                i += 2
            } else if c >= 0xDC00 && c <= 0xDFFF {
                return false
            } else {
                i += 1
            }
        }
        return true
    }
    let sample16n = String(repeating: "A", count: 32)
    let sample16n1 = String(repeating: "B", count: 64) + "。"
    let sampleEmojiBoundary = String(repeating: "x", count: 15) + "🚀" + String(repeating: "y", count: 15) + "👨‍👩‍👧‍👦!"
    let c1 = SkyLightDriver.splitSafeUTF16Chunks(sample16n, maxUTF16Units: 16)
    let c2 = SkyLightDriver.splitSafeUTF16Chunks(sample16n1, maxUTF16Units: 16)
    let c3 = SkyLightDriver.splitSafeUTF16Chunks(sampleEmojiBoundary, maxUTF16Units: 16)
    let allValid = (c1 + c2 + c3).allSatisfy { !$0.isEmpty && validUTF16Surrogates($0) }
    expect("surrogate_pair_and_16n_chunk_boundaries_safe",
           c1.joined() == sample16n && c2.joined() == sample16n1 && c3.joined() == sampleEmojiBoundary
           && c3.contains(where: { $0.contains("🚀") }) && c3.contains(where: { $0.contains("👨‍👩‍👧‍👦") })
           && allValid,
           "c1=\(c1.count) c2=\(c2.count) c3=\(c3)")
}

// 12. 附件保护：输入框含 AXImage 附件 -> draft_has_attachments，零写入零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    let img = AXUIElement(role: "AXImage", desc: "attachment.png")
    ta.add(img); win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false)
    expect("attachment_draft_protected",
           !res.ok && res.detail == "preflight_draft_has_attachments"
           && SimEnv.axWrites == 0 && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0,
           "detail=\(res.detail ?? "")")
}

// 13. 写入后输入框不可读（noSubmit 写校验）-> write_unverified_unreadable，零提交零清空
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    SimEnv.onSkylightChunk = { _ in ta.valueUnreadable = true }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello world", allowFlash: false, noSubmit: true)
    expect("post_write_unreadable_aborts_without_submit_or_clear",
           !res.ok && res.detail == "write_unverified_unreadable"
           && SimEnv.skylightReturnCount == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
           "detail=\(res.detail ?? "")")
}

// 14. 短文本（<=80，noSubmit 写校验）走 SkyLight -> 仍全程零剪贴板
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha - Antigravity")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let text80 = String(repeating: "短", count: 80)
    SimEnv.onSkylightChunk = { chunk in ta.value = (ta.value ?? "") + chunk }
    var actual = ""
    SimEnv.onDelete = { actual = ta.value ?? ""; ta.value = "" }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text80, allowFlash: false, noSubmit: true)
    expect("short_text_empty_readback_no_clipboard_fallback",
           res.ok && (res.detail ?? "").hasPrefix("skylight_no_submit_verified:")
           && actual == text80 && SimEnv.pidChunkCount == 0 && SimEnv.axWrites == 0
           && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0 && SimEnv.skylightPasteCount == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "") cbR=\(SimEnv.clipboardReads) cbW=\(SimEnv.clipboardWrites)")
}

// 15. AX 首次写后不可读（noSubmit 写校验）-> 立即中止 write_unverified_unreadable，绝不继续跨通道写 SkyLight
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    ta.onSetValue = { _ in ta.valueUnreadable = true }
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello world", allowFlash: false, noSubmit: true)
    expect("ax_write_unreadable_stops_immediately_no_cross_channel_write",
           !res.ok && res.detail == "write_unverified_unreadable" && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0,
           "detail=\(res.detail ?? "") slChunks=\(SimEnv.skylightChunkCount)")
}

// 16. 曾读到已写入正文随后转空（noSubmit 写校验）-> write_unverified_state_lost，绝不误判为 react_requires_active_window
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let text65 = String(repeating: "a", count: 65)
    var seen = 0
    SimEnv.onSkylightChunk = { chunk in
        seen += 1
        ta.value = seen <= 2 ? String(repeating: "a", count: seen * 16) : ""
    }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text65, allowFlash: false, noSubmit: true)
    expect("post_input_empty_never_returns_react_requires_active_window",
           !res.ok && res.detail == "write_unverified_state_lost" && SimEnv.skylightReturnCount == 0,
           "detail=\(res.detail ?? "")")
}

// 17. 同级兄弟附件节点 + checkDrafts 均被拦截（draft_has_attachments），零写入零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let box = AXUIElement(role: "AXGroup", frame: RectDTO(x: 380, y: 660, width: 640, height: 160))
    let img = AXUIElement(role: "AXImage", desc: "screenshot.png")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    box.add(img); box.add(ta); win.add(box); app.windows = [win]
    SimEnv.reset(app)
    let draft = AXTreeReader.checkDrafts(appName: "Antigravity", pid: 1, windowTitle: "Alpha")
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hi", allowFlash: false)
    expect("sibling_attachment_and_check_drafts_blocked",
           !draft.allEmpty && !res.ok && res.detail == "preflight_draft_has_attachments" && SimEnv.axWrites == 0 && SimEnv.skylightReturnCount == 0,
           "draft.allEmpty=\(draft.allEmpty) detail=\(res.detail ?? "")")
}

// 18. 邻近 Remove attachment 按钮被附件守卫在写前拦截，且邻近 Remove/Delete 按钮绝不被误按为发送按钮
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let rmAttachBtn = AXUIElement(role: "AXButton", title: "Remove attachment", value: "", frame: RectDTO(x: 960, y: 710, width: 40, height: 30))
    var removedAttach = false
    rmAttachBtn.onPress = { removedAttach = true; return .success }
    win.add(ta); win.add(rmAttachBtn); app.windows = [win]
    SimEnv.reset(app)
    let resAttach = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false)

    let app2 = AXUIElement(role: "AXApplication")
    let win2 = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta2 = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let rmBtn = AXUIElement(role: "AXButton", title: "Remove item", value: "", frame: RectDTO(x: 960, y: 710, width: 40, height: 30))
    var removedItem = false
    rmBtn.onPress = { removedItem = true; return .success }
    win2.add(ta2); win2.add(rmBtn); app2.windows = [win2]
    SimEnv.reset(app2)
    let resItem = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false)
    _ = resItem

    expect("remove_attachment_button_never_pressed",
           !resAttach.ok && resAttach.detail == "preflight_draft_has_attachments" && !removedAttach
           && !resItem.ok && !removedItem && SimEnv.pressCount == 0,
           "attachDetail=\(resAttach.detail ?? "") removedAttach=\(removedAttach) removedItem=\(removedItem) press=\(SimEnv.pressCount) pidRet=\(SimEnv.pidReturnCount)")
}

// 19. 清理前并发内容变异（noSubmit 写校验：65 字核验后变成 1 字）-> 最终复核拦截，零清理零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let text65 = String(repeating: "x", count: 64) + "."
    var written = ""
    var fullReads = 0
    SimEnv.onSkylightChunk = { chunk in written += chunk }
    SimEnv.onReadValue = { elem in
        guard elem === ta else { return nil }
        if written.count < text65.count { return written }
        fullReads += 1
        return fullReads == 1 ? written : "."
    }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text65, allowFlash: false, noSubmit: true)
    expect("pre_submit_concurrent_mutation_blocked",
           !res.ok && res.detail == "cleanup_aborted_content_changed" && SimEnv.skylightReturnCount == 0 && SimEnv.pidDeleteCount == 0,
           "detail=\(res.detail ?? "") ret=\(SimEnv.skylightReturnCount)")
}

// 20. 前后空白保留 + 异步两次相同半截值不提前退出（noSubmit 写校验），第 3 次完整收敛
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let padded = "   hello world\n"
    var written = ""
    var postReads = 0
    var verifiedText = ""
    SimEnv.onSkylightChunk = { chunk in written += chunk }
    SimEnv.onSkylightShiftReturn = { written += "\n" }
    SimEnv.onDelete = { verifiedText = written; written = "" }
    SimEnv.onReadValue = { elem in
        guard elem === ta else { return nil }
        if !verifiedText.isEmpty { return "" }
        if written.count < padded.count { return written }
        postReads += 1
        if postReads <= 2 { return "   hello" }
        return written
    }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: padded, allowFlash: false, noSubmit: true)
    expect("outer_whitespace_preserved_and_async_partial_waits",
           res.ok && (res.detail ?? "").hasPrefix("skylight_no_submit_verified:") && verifiedText == padded && SimEnv.skylightReturnCount == 0,
           "ok=\(res.ok) verified=\(verifiedText.debugDescription) detail=\(res.detail ?? "")")
}

// 21. Tier 1 PID 65 UTF-16 覆盖模型（noSubmit 写校验）-> 第 2 块即早停返回 chunk_overwrite_detected
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.pid, ta)
    let text65 = "R4 立即执行 tmp/synapse-3b1d541/r4.txt。三项一次做完，自己查漏修完再报。只交调研或测试全绿不予验收。"
    SimEnv.onPidChunk = { chunk in ta.value = chunk }
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text65, allowFlash: false, noSubmit: true)
    expect("pid_65_utf16_overwrite_stops_early_at_chunk2",
           !res.ok && res.detail == "chunk_overwrite_detected"
           && SimEnv.pidChunkCount == 2 && SimEnv.skylightChunkCount == 0 && SimEnv.pidReturnCount == 0,
           "detail=\(res.detail ?? "") pidChunks=\(SimEnv.pidChunkCount) slChunks=\(SimEnv.skylightChunkCount)")
}

// 22. SkyLight 正常追加但回读滞后 1 块（noSubmit 写校验）-> 不误判覆盖，完整核验 65 字并清理
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, ta)
    let text65 = "R4 立即执行 tmp/synapse-3b1d541/r4.txt。三项一次做完，自己查漏修完再报。只交调研或测试全绿不予验收。"
    var chunksLog: [String] = []
    var cleaned = false
    SimEnv.onSkylightChunk = { chunk in chunksLog.append(chunk) }
    SimEnv.onDelete = { cleaned = true }
    SimEnv.onReadValue = { elem in
        guard elem === ta else { return nil }
        if cleaned { return "" }
        if chunksLog.isEmpty { return "" }
        let full = chunksLog.joined()
        if full.count < text65.count {
            return chunksLog.dropLast().joined()
        }
        return full
    }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text65, allowFlash: false, noSubmit: true)
    expect("lag_1_chunk_normal_append_succeeds",
           res.ok && (res.detail ?? "").hasPrefix("skylight_no_submit_verified:") && chunksLog.joined() == text65 && SimEnv.skylightReturnCount == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "") ret=\(SimEnv.skylightReturnCount)")
}

// 23. 写后窗口标题从 Alpha 变为 Beta（noSubmit 写校验），必须标注状态未知并停止清理/提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    ta.onSetValue = { s in ta.value = s; win.title = "Beta" }
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false, noSubmit: true)
    expect("target_window_switch_mid_flight_blocked",
           !res.ok && res.detail == "write_unverified_session_changed" && SimEnv.axWrites == 1 && SimEnv.pidReturnCount == 0 && SimEnv.pressCount == 0,
           "detail=\(res.detail ?? "") ret=\(SimEnv.pidReturnCount)")
}

// 24. Send feedback 按钮绝不误按（且共享编辑器实际提交在写前即退避，零按压零发键）
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let fbBtn = AXUIElement(role: "AXButton", title: "Send feedback", value: "", frame: RectDTO(x: 960, y: 710, width: 80, height: 30))
    var fbPressed = false
    fbBtn.onPress = { fbPressed = true; return .success }
    win.add(ta); win.add(fbBtn); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false, strictAtomic: true)
    expect("send_feedback_button_never_pressed",
           !res.ok && res.detail == "preflight_shared_editor_non_atomic_submit" && !fbPressed && SimEnv.pressCount == 0 && SimEnv.pidReturnCount == 0,
           "fbPressed=\(fbPressed) press=\(SimEnv.pressCount) detail=\(res.detail ?? "")")
}

// 25. noSubmit 清理前内容被用户追加修改 -> cleanup_aborted_content_changed，绝不发 Delete 擦除用户内容
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    var reads = 0
    ta.onSetValue = { s in ta.value = s }
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    SimEnv.onReadValue = { elem in
        guard elem === ta else { return nil }
        if (ta.value ?? "").isEmpty { return "" }
        reads += 1
        return reads == 1 ? ta.value : ((ta.value ?? "") + "USER_ADD")
    }
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false, noSubmit: true)
    expect("cleanup_aborted_when_user_modifies_content",
           !res.ok && res.detail == "cleanup_aborted_content_changed" && SimEnv.pidDeleteCount == 0,
           "detail=\(res.detail ?? "") del=\(SimEnv.pidDeleteCount)")
}

// 26. Tier 1 写后新增附件（noSubmit 写校验）-> 拦截 write_unverified_attachments_changed，零提交零删除
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    ta.onSetValue = { s in
        ta.value = s
        ta.add(AXUIElement(role: "AXImage", desc: "pasted_after_write.png"))
    }
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(appName: "ZCode", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: false, noSubmit: true)
    expect("tier1_post_write_attachment_blocked",
           !res.ok && res.detail == "write_unverified_attachments_changed" && SimEnv.axWrites == 1 && SimEnv.pidReturnCount == 0 && SimEnv.pressCount == 0,
           "detail=\(res.detail ?? "") ret=\(SimEnv.pidReturnCount)")
}

// 27. pid_nil_to_empty（noSubmit 写校验）：PID 写后回读先 nil 后空 -> 立即中止 write_unverified_unreadable，绝不跨通道追写 SkyLight
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 120))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.pid, ta)
    var written = ""
    var emptyReads = 0
    SimEnv.onPidChunk = { chunk in
        written += chunk
        if SimEnv.pidChunkCount == 5 { ta.valueUnreadable = true }
    }
    SimEnv.onSleep = { delay in
        if delay == 60_000 && SimEnv.unreadableReads == 1 { ta.valueUnreadable = false }
    }
    SimEnv.onReadValue = { elem in
        guard elem === ta else { return nil }
        if SimEnv.pidChunkCount == 5 { emptyReads += 1 }
        return ""
    }
    let text65 = String(repeating: "a", count: 65)
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text65, allowFlash: false, noSubmit: true)
    expect("pid_nil_to_empty_stops_no_cross_channel_write",
           !res.ok && res.detail == "write_unverified_unreadable"
           && SimEnv.pidChunkCount == 5 && written == text65 && SimEnv.unreadableReads == 1 && emptyReads >= 1
           && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0 && SimEnv.pidReturnCount == 0
           && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
           "detail=\(res.detail ?? "") nil=\(SimEnv.unreadableReads) empty=\(emptyReads) events=\(SimEnv.eventLog)")
}

// 28. 与输入框无关的网页远端图片不误判为附件（对照：紧邻输入框附件仍拦截）
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let web = AXUIElement(role: "AXWebArea", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let farBanner = AXUIElement(role: "AXImage", desc: "hero_banner.png", frame: RectDTO(x: 20, y: 20, width: 300, height: 100))
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    web.add(farBanner); web.add(ta); win.add(web); app.windows = [win]
    SimEnv.reset(app)
    let draft = AXTreeReader.checkDrafts(appName: "Antigravity", pid: 1, windowTitle: "Alpha")
    let hasAtt = AXTreeReader.hasComposerAttachments(ta)
    expect("unrelated_webpage_image_not_blocked_as_attachment",
           draft.allEmpty && !hasAtt,
           "draft.allEmpty=\(draft.allEmpty) hasAtt=\(hasAtt)")
}

// 29. Tier 2 微闪共享编辑器实际提交（noSubmit=false）写前直接安全退避 -> 零粘贴、零切窗、零提交
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    configure(.flash, ta)
    var submitted = [String]()
    SimEnv.onPaste = { ta.value = $0 }
    SimEnv.onFlashReturn = { submitted.append(ta.value ?? "") }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello", allowFlash: true, strictAtomic: true)
    expect("flash_unverified_not_marked_ok",
           !res.ok && res.detail == "preflight_shared_editor_non_atomic_submit" && submitted.isEmpty && (ta.value ?? "").isEmpty
           && SimEnv.pasteCount == 0 && SimEnv.flashReturnCount == 0 && SimEnv.focusCalls == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "")")
}

// 30. 空白 Electron/Chromium AXTextArea（noSubmit 写校验）：写前直接选 SkyLight，绝不误走 AXSetValue
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    ta.valueSettable = true
    ta.domClasses = ["lexical-editor", "contenteditable"]
    ta.onSetValue = { _ in /* Chromium 静默忽略 AXSetValue */ }
    win.add(ta); app.windows = [win]
    SimEnv.reset(app)
    app.focusedElement = ta
    var buf = ""
    var verified = [String]()
    SimEnv.onSkylightChunk = { chunk in buf += chunk; ta.value = buf }
    SimEnv.onDelete = { verified.append(buf); buf = ""; ta.value = "" }
    let res = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: "hello electron", allowFlash: false, noSubmit: true)
    expect("blank_electron_dom_textarea_prefers_skylight_over_ax_set_value",
           res.ok && (res.detail ?? "").hasPrefix("skylight_no_submit_verified:")
           && SimEnv.axWrites == 0 && verified == ["hello electron"] && SimEnv.skylightReturnCount == 0,
           "detail=\(res.detail ?? "") axWrites=\(SimEnv.axWrites) verified=\(verified)")
}

__DELIVERY_CASES__
print(failed == 0 ? "native decision tests: all passed (\(total)/\(total))" : "native decision tests: \(failed) failed")
exit(failed == 0 ? 0 : 1)
'''


def section(source: str, start: str, end: str = "") -> str:
    first = source.index(start)
    return source[first:source.index(end, first) if end else None]


def editor_source(ax: str, desk: str, sky: str) -> str:
    """所有原生投递夹具共用同一段生产源码，避免各自漏掉新增的依赖。"""
    # 保留生产决策和辅助方法。仅跳过 jump、菜单、截屏等与后台投递无关的系统操作。
    reader = (
        section(ax, "enum AXTreeReader {", "    static func jumpToSession(")
        + section(ax, "    private static func dumpElement(", "    /// 通过 macOS 原生菜单栏")
        + section(ax, "    struct RetractResidueResultDTO: Codable, Equatable {")
    )
    keys = (
        section(desk, "enum KeySpec {", "    private static let keyCodes:")
        + '    private static let keyCodes: [String: CGKeyCode] = ["return":36,"a":0,"v":9,"delete":117]\n'
        + section(desk, "    static func parse(_ combo:", "struct ClipboardSnapshot {")
    )
    desktop = (
        section(desk, "    static func sendKeyToPid(", "    static func click(")
        + section(desk, "    static func pasteText(", "    static func screenshot(")
        + section(desk, "    struct LaunchAppResultDTO: Codable {", "    private static let knownBundleIds:")
    )
    stubs = (STUB_SWIFT.replace("__PROD_KEYS__", keys)
             .replace("__PROD_DESKTOP__", desktop)
             .replace("__PROD_SKYLIGHT__", section(sky, "    static func splitSafeUTF16Chunks(")))
    return stubs + "\n" + reader + "\n"


def build_source() -> str:
    ax = AXTREE_SRC.read_text(encoding="utf-8")
    desk = DESKTOP_SRC.read_text(encoding="utf-8")
    sky = SKYLIGHT_SRC.read_text(encoding="utf-8")
    tests = TESTS_MAIN.replace("__DELIVERY_CASES__", DELIVERY_CASES.read_text(encoding="utf-8"))
    source = (editor_source(ax, desk, sky) + tests).replace("usleep(", "_simSleep(")
    if (re.findall(r"^import .*", source, re.M) != ["import Foundation"]
            or re.search(r"\b(Process|URLSession|NSAppleScript|dlopen|dlsym|connect|socket|system|execv)\(", source)):
        raise RuntimeError("unexpected OS dependency in native test harness")
    return source


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="synapse-native-dec-") as td:
        tdir = Path(td)
        src = tdir / "main.swift"
        bin_path = tdir / "native_decisions"
        src.write_text(build_source(), encoding="utf-8")
        comp = subprocess.run(["swiftc", "-O", str(src), "-o", str(bin_path)], capture_output=True, text=True)
        if comp.returncode != 0:
            sys.stderr.write(comp.stderr)
            return comp.returncode
        run = subprocess.run([str(bin_path)], capture_output=False)
        return run.returncode


if __name__ == "__main__":
    raise SystemExit(main())
