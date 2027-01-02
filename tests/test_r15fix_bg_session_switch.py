#!/usr/bin/env python3
"""R15fix 真实编译 Swift 原生引擎 + 生产 MCP (`synapse.cli mcp`) 组合回归套件。

直接编译生产 `native/Sources/AXTree.swift` + `SkyLightDriver.swift` + `DesktopActor.swift` 核心决策代码为
独立可执行二进制（注入内存 AX 树与受控宿主状态文件，零触碰真实桌面/剪贴板/真实宿主），并通过真实生产 MCP
stdio JSON-RPC 进程验证新版会话切换规则：
- 前台目标宿主绝不自动切会话，必须安全等待（waiting_target），待自然切回后单次投递与 inline 取终答；
- 后台目标宿主仅在无激活/无打扰/无剪贴板/无草稿与附件/目标唯一可信/原会话唯一可识别且可自动恢复全部满足时，
  暂时切往 B 投递（经真实权威存储核验实收），并自动切回原会话 A 且核实恢复；
- 原会话不可识别/歧义/含草稿或附件时绝不切走，转安全等待；
- 显式窗口严格区分「目标会话不在当前页（可等待/后台可恢复切换）」与「无效/歧义窗口（不等待）」；
- 切前/写前/切回前每步复核，用户接手转前台、主动选第三会话 C 或出现草稿/附件时严禁覆盖或抢回；
- 失败恢复、取消、冷启动不代切、用户主动 jump 保留、并发多单防互相切串。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from synapse import bus

REPO_ROOT = Path(__file__).resolve().parent.parent
AXTREE_SRC = REPO_ROOT / "native/Sources/AXTree.swift"
SKYLIGHT_SRC = REPO_ROOT / "native/Sources/SkyLightDriver.swift"
DESKTOP_SRC = REPO_ROOT / "native/Sources/DesktopActor.swift"
DECISION_TEST_PY = REPO_ROOT / "tests/run_native_decision_tests.py"


HARNESS_DRIVER_SWIFT = r'''
import Darwin

@_silgen_name("flock")
private func _r15fix_flock(_ fd: Int32, _ op: Int32) -> Int32

// MARK: - 真实编译原生 AXTreeReader 的可控宿主 CLI 驱动（供生产 MCP / adapters.py 直接调用）

struct HarnessSidebarRowState: Codable {
    var label: String
    var selected: Bool
}

struct HarnessWindowState: Codable {
    var title: String
    var webTitle: String?
    var hasSidebar: Bool
    var sidebarRows: [HarnessSidebarRowState]
    var currentSession: String
    var draftsBySession: [String: String]
    var attachmentsBySession: [String: Bool]
    var hideComposerForSessions: [String]
    var useSelectionFlag: Bool
    var useTitleUpdate: Bool
    var useWebTitleOnly: Bool
    var minimized: Bool
}

struct HarnessAppState: Codable {
    var appName: String
    var isHidden: Bool
    var route: String
    var windows: [HarnessWindowState]
    var midflightAction: String?
    var blockRestoreSwitch: Bool
}

struct HarnessHostState: Codable {
    var frontmostApp: String
    var clipboard: String
    var apps: [String: HarnessAppState]
    var transcriptPathsBySession: [String: String]
    var codexRolloutPathsBySession: [String: String]
    var agyNextStepBySession: [String: Int]
    var writesBySession: [String: Int]
    var focusCallsTotal: Int
    var clipboardReadsTotal: Int
    var clipboardWritesTotal: Int
    var pressCountTotal: Int
    var skyClickCountTotal: Int
    var lastSwitchReport: AXTreeReader.SessionSwitchReport?
    var lastActionDetail: String?
    var forbiddenOps: [String]
    var switchTimeline: [String]
}

struct HarnessCLIResponse: Encodable {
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
}

func _harnessFlagValue(_ args: [String], _ names: [String]) -> String? {
    var i = 1
    while i < args.count {
        if names.contains(args[i]), i + 1 < args.count {
            return args[i + 1]
        }
        i += 1
    }
    return nil
}

func _harnessHasFlag(_ args: [String], _ names: [String]) -> Bool {
    return args.dropFirst().contains(where: { names.contains($0) })
}

func _appendAuthoritativeSessionMessage(
    state: inout HarnessHostState,
    sessionTitle: String,
    text: String
) {
    if let agyPath = state.transcriptPathsBySession[sessionTitle], !agyPath.isEmpty {
        let step = state.agyNextStepBySession[sessionTitle] ?? 11
        state.agyNextStepBySession[sessionTitle] = step + 1
        let obj: [String: Any] = [
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": "<USER_REQUEST>\n\(text)\n</USER_REQUEST>",
        ]
        if let data = try? JSONSerialization.data(withJSONObject: obj),
           var line = String(data: data, encoding: .utf8) {
            line += "\n"
            let url = URL(fileURLWithPath: agyPath)
            if let fh = try? FileHandle(forWritingTo: url) {
                fh.seekToEndOfFile()
                if let d = line.data(using: .utf8) { fh.write(d) }
                try? fh.close()
            } else {
                try? line.write(to: url, atomically: true, encoding: .utf8)
            }
        }
    }
    if let cxPath = state.codexRolloutPathsBySession[sessionTitle], !cxPath.isEmpty {
        let url = URL(fileURLWithPath: cxPath)
        let ev1: [String: Any] = [
            "type": "event_msg",
            "payload": ["type": "task_started", "turn_attribution": ["turn_trigger": "composer"]],
        ]
        let ev2: [String: Any] = [
            "type": "response_item",
            "payload": [
                "type": "message",
                "role": "user",
                "content": [["type": "input_text", "text": text]],
            ],
        ]
        var block = ""
        for obj in [ev1, ev2] {
            if let data = try? JSONSerialization.data(withJSONObject: obj),
               let line = String(data: data, encoding: .utf8) {
                block += line + "\n"
            }
        }
        if let fh = try? FileHandle(forWritingTo: url) {
            fh.seekToEndOfFile()
            if let d = block.data(using: .utf8) { fh.write(d) }
            try? fh.close()
        } else {
            try? block.write(to: url, atomically: true, encoding: .utf8)
        }
    }
    state.writesBySession[sessionTitle, default: 0] += 1
}

func _printJSONAndExit<T: Encodable>(_ value: T, code: Int32) -> Never {
    let enc = JSONEncoder()
    enc.outputFormatting = [.sortedKeys]
    if let data = try? enc.encode(value), let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"ok\":false,\"detail\":\"encode_failed\"}")
    }
    exit(code)
}

func _runHarnessCLI() {
    let args = Array(CommandLine.arguments.dropFirst())
    guard let op = args.first else {
        _printJSONAndExit(HarnessCLIResponse(ok: false, action: "unknown", detail: "missing_op", app: nil, pid: nil, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 2)
    }
    if op == "dismiss-notify" {
        _printJSONAndExit(HarnessCLIResponse(ok: true, action: "dismiss-notify", detail: "dismissed", app: nil, pid: nil, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 0)
    }

    guard let statePath = ProcessInfo.processInfo.environment["SYNAPSE_R15FIX_STATE"], !statePath.isEmpty else {
        _printJSONAndExit(HarnessCLIResponse(ok: false, action: op, detail: "missing_state_env", app: nil, pid: nil, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 2)
    }

    // 跨进程按宿主状态文件串行加锁（模拟 GUIServer 串行 rpcQueue + DesktopActor 按 PID 文件锁）
    let lockPath = statePath + ".lock"
    let lockFd = Darwin.open(lockPath, O_CREAT | O_RDWR, 0o600)
    if lockFd >= 0 {
        _ = _r15fix_flock(lockFd, LOCK_EX)
    }
    defer {
        if lockFd >= 0 {
            _ = _r15fix_flock(lockFd, LOCK_UN)
            Darwin.close(lockFd)
        }
    }

    let stateURL = URL(fileURLWithPath: statePath)
    guard let rawData = try? Data(contentsOf: stateURL),
          var hostState = try? JSONDecoder().decode(HarnessHostState.self, from: rawData) else {
        _printJSONAndExit(HarnessCLIResponse(ok: false, action: op, detail: "state_read_failed", app: nil, pid: nil, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 2)
    }

    func saveState() {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let out = try? enc.encode(hostState) {
            let tmpURL = URL(fileURLWithPath: statePath + ".tmp.\(getpid())")
            try? out.write(to: tmpURL)
            _ = Darwin.rename(tmpURL.path, statePath)
        }
    }

    if ["focus", "paste", "key", "wait-idle", "draft-check"].contains(op) || _harnessHasFlag(args, ["--allow-flash"]) {
        hostState.forbiddenOps.append(args.joined(separator: " "))
        saveState()
        _printJSONAndExit(HarnessCLIResponse(ok: false, action: op, detail: "forbidden_op", app: nil, pid: nil, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 1)
    }

    let appName = _harnessFlagValue(args, ["--app", "-a"]) ?? "Antigravity"
    guard var appState = hostState.apps[appName] else {
        _printJSONAndExit(HarnessCLIResponse(ok: false, action: op, detail: "app_not_running", app: appName, pid: nil, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 1)
    }

    // 构造真实内存 AX 树并接入生产 AXTreeReader
    let axApp = AXUIElement(role: "AXApplication")
    var winNodes: [AXUIElement] = []
    var winWebs: [AXUIElement] = []
    var winInputs: [AXUIElement] = []
    var winRowMap: [[(AXUIElement, Int)]] = []
    var winSidebars: [AXUIElement?] = []
    var activeWinIndex = 0
    var emptyReadsAfterSubmit = 0
    var midflightFired = false
    var submittedTextInThisCall: [(String, String)] = []

    func syncWindowDOM(_ wIdx: Int) {
        let ws = appState.windows[wIdx]
        let winEl = winNodes[wIdx]
        let webEl = winWebs[wIdx]
        let inputEl = winInputs[wIdx]
        winEl.title = ws.title
        winEl.minimized = ws.minimized
        if let wt = ws.webTitle {
            webEl.title = wt
        } else {
            webEl.title = nil
        }
        for (rowEl, rIdx) in winRowMap[wIdx] {
            rowEl.selected = ws.sidebarRows[rIdx].selected
        }
        let cur = ws.currentSession
        let hideComp = ws.hideComposerForSessions.contains(cur)
        webEl.children = []
        if let sb = winSidebars[wIdx] {
            webEl.add(sb)
        }
        if !hideComp {
            webEl.add(inputEl)
            inputEl.value = ws.draftsBySession[cur] ?? ""
            inputEl.children = []
            if ws.attachmentsBySession[cur] == true {
                inputEl.add(AXUIElement(role: "AXImage", desc: "attachment.png"))
            }
        }
    }

    func switchWindowSession(_ wIdx: Int, to label: String, rowIndex: Int? = nil, recordTimeline: Bool = true) {
        var ws = appState.windows[wIdx]
        ws.currentSession = label
        if ws.useSelectionFlag {
            for i in 0..<ws.sidebarRows.count {
                if let targetIdx = rowIndex {
                    ws.sidebarRows[i].selected = (i == targetIdx)
                } else {
                    ws.sidebarRows[i].selected = (ws.sidebarRows[i].label == label)
                }
            }
        }
        if ws.useTitleUpdate {
            if ws.useWebTitleOnly {
                ws.title = appState.appName
                ws.webTitle = label
            } else {
                ws.title = "\(label) - \(appState.appName)"
                ws.webTitle = "\(label) - \(appState.appName)"
            }
        }
        appState.windows[wIdx] = ws
        if recordTimeline {
            hostState.switchTimeline.append("\(appName):switch:\(label)")
        }
        syncWindowDOM(wIdx)
    }

    for wIdx in 0..<appState.windows.count {
        let ws = appState.windows[wIdx]
        let winEl = AXUIElement(role: "AXWindow", title: ws.title, frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
        winEl.minimized = ws.minimized
        let webEl = AXUIElement(role: "AXWebArea", title: ws.webTitle, frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
        let inputEl = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
        var rowsForWin: [(AXUIElement, Int)] = []
        var sbEl: AXUIElement? = nil
        if ws.hasSidebar {
            let sb = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
            sb.subrole = "AXLandmarkNavigation"
            for rIdx in 0..<ws.sidebarRows.count {
                let rs = ws.sidebarRows[rIdx]
                let rowEl = AXUIElement(
                    role: "AXRow",
                    title: rs.label,
                    value: "",
                    frame: RectDTO(x: 8, y: 80 + Double(rIdx) * 40.0, width: 240, height: 32)
                )
                rowEl.selected = rs.selected
                rowEl.onPress = {
                    activeWinIndex = wIdx
                    if appState.blockRestoreSwitch && !submittedTextInThisCall.isEmpty {
                        return .failure
                    }
                    switchWindowSession(wIdx, to: rs.label, rowIndex: rIdx, recordTimeline: true)
                    if !midflightFired, let mf = appState.midflightAction {
                        if mf == "fg_after_switch_before_write" {
                            midflightFired = true
                            appState.midflightAction = nil
                            hostState.frontmostApp = appName
                            NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
                        } else if mf == "third_session_after_switch_before_write" {
                            midflightFired = true
                            appState.midflightAction = nil
                            switchWindowSession(wIdx, to: "ThirdC", rowIndex: nil, recordTimeline: true)
                        }
                    }
                    return .success
                }
                sb.add(rowEl)
                rowsForWin.append((rowEl, rIdx))
            }
            sbEl = sb
        }
        winEl.add(webEl)
        axApp.windows.append(winEl)
        winNodes.append(winEl)
        winWebs.append(webEl)
        winInputs.append(inputEl)
        winRowMap.append(rowsForWin)
        winSidebars.append(sbEl)
        syncWindowDOM(wIdx)
    }

    SimEnv.reset(axApp)
    SimEnv.pasteboardText = hostState.clipboard
    SimEnv.runningAppHidden = appState.isHidden
    let frontPid: Int32 = (hostState.frontmostApp == appName) ? 1 : 999
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(frontPid)

    let routeEnum: InputRoute = {
        switch appState.route {
        case "ax": return .ax
        case "pid": return .pid
        case "flash": return .flash
        default: return .sky
        }
    }()
    for inp in winInputs {
        configure(routeEnum, inp)
        inp.onSetValue = { s in
            let wIdx = activeWinIndex
            let cur = appState.windows[wIdx].currentSession
            appState.windows[wIdx].draftsBySession[cur] = (appState.windows[wIdx].draftsBySession[cur] ?? "") + s
            inp.value = appState.windows[wIdx].draftsBySession[cur]
        }
    }

    func appendChunk(_ ch: String) {
        let wIdx = activeWinIndex
        let cur = appState.windows[wIdx].currentSession
        appState.windows[wIdx].draftsBySession[cur] = (appState.windows[wIdx].draftsBySession[cur] ?? "") + ch
        winInputs[wIdx].value = appState.windows[wIdx].draftsBySession[cur]
    }
    func commitSubmit() {
        let wIdx = activeWinIndex
        let cur = appState.windows[wIdx].currentSession
        let body = appState.windows[wIdx].draftsBySession[cur] ?? ""
        submittedTextInThisCall.append((cur, body))
        hostState.switchTimeline.append("\(appName):submit:\(cur)")
        appState.windows[wIdx].draftsBySession[cur] = ""
        winInputs[wIdx].value = ""
        _appendAuthoritativeSessionMessage(state: &hostState, sessionTitle: cur, text: body)
    }

    SimEnv.onPidChunk = appendChunk
    SimEnv.onSkylightChunk = appendChunk
    SimEnv.onSkylightShiftReturn = { appendChunk("\n") }
    SimEnv.onPidReturn = commitSubmit
    SimEnv.onSkylightReturn = commitSubmit
    SimEnv.onReadValue = { elem in
        guard let wIdx = winInputs.firstIndex(where: { $0 === elem }) else { return nil }
        let cur = appState.windows[wIdx].currentSession
        let val = appState.windows[wIdx].draftsBySession[cur] ?? ""
        if val.isEmpty && !submittedTextInThisCall.isEmpty {
            emptyReadsAfterSubmit += 1
            // 默认在确认稳定清空之后接手。另有反例在首次空值时接手，必须拒绝出具证明。
            if appState.midflightAction == "third_session_while_clearing" && emptyReadsAfterSubmit == 1 {
                midflightFired = true
                appState.midflightAction = nil
                switchWindowSession(wIdx, to: "ThirdC", rowIndex: nil, recordTimeline: true)
            }
            guard emptyReadsAfterSubmit == 2 else { return val }
            if !midflightFired, let mf = appState.midflightAction {
                if mf == "fg_before_restore" {
                    midflightFired = true
                    appState.midflightAction = nil
                    hostState.frontmostApp = appName
                    NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
                } else if mf == "third_session_before_restore" {
                    midflightFired = true
                    appState.midflightAction = nil
                    switchWindowSession(wIdx, to: "ThirdC", rowIndex: nil, recordTimeline: true)
                } else if mf == "draft_before_restore" {
                    midflightFired = true
                    appState.midflightAction = nil
                    appState.windows[wIdx].draftsBySession[cur] = "用户提交后刚输入的新草稿"
                    winInputs[wIdx].value = "用户提交后刚输入的新草稿"
                    return ""
                }
            }
        }
        return val
    }

    if op == "bg-send" {
        let winFilter = _harnessFlagValue(args, ["--window", "--title"])
        let sessFilter = _harnessFlagValue(args, ["--session", "--session-title"])
        let text = _harnessFlagValue(args, ["--text"]) ?? ""
        let dryRun = _harnessHasFlag(args, ["--dry-run"])
        let noSubmit = _harnessHasFlag(args, ["--no-submit"])
        let strictAtomic = _harnessHasFlag(args, ["--strict-atomic"])
        let minIdle = _harnessFlagValue(args, ["--min-idle"]).flatMap(Double.init) ?? 0.0

        let detailed = AXTreeReader.backgroundSendDetailed(
            appName: appName,
            pid: 1,
            windowTitle: winFilter,
            sessionTitle: sessFilter,
            text: text,
            dryRun: dryRun,
            allowFlash: false,
            noSubmit: noSubmit,
            minIdleSeconds: minIdle,
            strictAtomic: strictAtomic
        )

        hostState.apps[appName] = appState
        hostState.focusCallsTotal += SimEnv.focusCalls
        hostState.clipboardReadsTotal += SimEnv.clipboardReads
        hostState.clipboardWritesTotal += SimEnv.clipboardWrites
        hostState.pressCountTotal += SimEnv.pressCount
        hostState.skyClickCountTotal += SimEnv.skyClickCount
        hostState.clipboard = SimEnv.pasteboardText
        hostState.lastSwitchReport = detailed.switchReport
        hostState.lastActionDetail = detailed.actionResult.detail
        saveState()

        let out = HarnessCLIResponse(
            ok: detailed.actionResult.ok,
            action: "bg-send",
            detail: detailed.actionResult.detail,
            app: appName,
            pid: 1,
            path: nil,
            sessionSwitched: detailed.switchReport.sessionSwitched,
            originalSessionRestored: detailed.switchReport.originalSessionRestored,
            restoreVerified: detailed.switchReport.restoreVerified,
            originalSessionLabel: detailed.switchReport.originalSessionLabel,
            switchDecision: detailed.switchReport.switchDecision,
            restoreDetail: detailed.switchReport.restoreDetail
        )
        _printJSONAndExit(out, code: detailed.actionResult.ok ? 0 : 1)
    }

    if op == "launch-prep" {
        let winFilter = _harnessFlagValue(args, ["--window", "--title"])
        let sessFilter = _harnessFlagValue(args, ["--session", "--session-title"])
        let prep = AXTreeReader.prepareSessionComposerForColdStart(
            appName: appName,
            pid: 1,
            windowTitle: winFilter,
            sessionTitle: sessFilter,
            allowFlash: false,
            allowSidebarSwitch: true
        )
        hostState.apps[appName] = appState
        hostState.focusCallsTotal += SimEnv.focusCalls
        hostState.pressCountTotal += SimEnv.pressCount
        hostState.skyClickCountTotal += SimEnv.skyClickCount
        hostState.lastActionDetail = prep.detail
        saveState()
        let out = HarnessCLIResponse(
            ok: prep.ready,
            action: "launch-prep",
            detail: prep.detail,
            app: appName,
            pid: 1,
            path: nil,
            sessionSwitched: prep.switched,
            originalSessionRestored: false,
            restoreVerified: false,
            originalSessionLabel: nil,
            switchDecision: prep.switched ? "coldstart_switched" : "coldstart_readonly",
            restoreDetail: nil
        )
        _printJSONAndExit(out, code: prep.ready ? 0 : 1)
    }

    if op == "jump-session" {
        let sessFilter = _harnessFlagValue(args, ["--session", "--title"]) ?? ""
        let res = AXTreeReader.jumpToRunningAppSession(appName: appName, pid: 1, sessionTitle: sessFilter)
        hostState.apps[appName] = appState
        hostState.focusCallsTotal += SimEnv.focusCalls
        hostState.pressCountTotal += SimEnv.pressCount
        hostState.skyClickCountTotal += SimEnv.skyClickCount
        hostState.lastActionDetail = res.detail
        saveState()
        let out = HarnessCLIResponse(
            ok: res.ok,
            action: "jump-session",
            detail: res.detail,
            app: appName,
            pid: 1,
            path: nil,
            sessionSwitched: nil,
            originalSessionRestored: nil,
            restoreVerified: nil,
            originalSessionLabel: nil,
            switchDecision: nil,
            restoreDetail: nil
        )
        _printJSONAndExit(out, code: res.ok ? 0 : 1)
    }

    _printJSONAndExit(HarnessCLIResponse(ok: false, action: op, detail: "unsupported_harness_op", app: appName, pid: 1, path: nil, sessionSwitched: nil, originalSessionRestored: nil, restoreVerified: nil, originalSessionLabel: nil, switchDecision: nil, restoreDetail: nil), code: 2)
}

_runHarnessCLI()
'''


def _compile_real_swift_harness(out_dir: Path) -> Path:
    """编译包含真实生产 AXTreeReader / SkyLightDriver / DesktopActor 决策逻辑的可执行 CLI 二进制。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_native_dec_mod", str(DECISION_TEST_PY))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ax = AXTREE_SRC.read_text(encoding="utf-8")
    desk = DESKTOP_SRC.read_text(encoding="utf-8")
    sky = SKYLIGHT_SRC.read_text(encoding="utf-8")
    source = (mod.editor_source(ax, desk, sky) + HARNESS_DRIVER_SWIFT).replace("usleep(", "_simSleep(")
    src_file = out_dir / "r15fix_gui_harness.swift"
    bin_file = out_dir / "r15fix-synapse-gui"
    src_file.write_text(source, encoding="utf-8")
    proc = subprocess.run(["swiftc", str(src_file), "-o", str(bin_file)], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"swiftc failed:\n{proc.stderr}")
    bin_file.chmod(0o755)
    return bin_file


class _McpStdioClient:
    """真实生产 MCP stdio JSON-RPC 客户端（直接拉起 `python3 -B -m synapse.cli mcp`）。"""

    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._lock = threading.Lock()
        self._req_id = 0
        self.init_resp = self.request("initialize", {"protocolVersion": "2025-03-26"})

    def request(self, method: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._lock:
            self._req_id += 1
            msg = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                stderr_text = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise RuntimeError(f"mcp_eof:{stderr_text}")
            return json.loads(line.decode("utf-8"))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        res = resp["result"]
        return {"isError": bool(res.get("isError")), "data": json.loads(res["content"][0]["text"])}

    def close(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
            self.proc.wait(timeout=2)


def _append_agy_user(tfile: Path, step: int, text: str) -> None:
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        }, ensure_ascii=False) + "\n")


def _append_agy_reply(tfile: Path, step: int, text: str) -> None:
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": text,
        }, ensure_ascii=False) + "\n")


def _init_agy_summaries_db(agy_root: Path, mapping: dict[str, str]) -> None:
    db_path = agy_root / "conversation_summaries.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
        for cid, title in mapping.items():
            db.execute("INSERT OR REPLACE INTO conversation_summaries (conversation_id, title) VALUES (?, ?)", (cid, title))
        db.commit()


def _init_codex_env(codex_home: Path, threads: list[tuple[str, Path, str]]) -> None:
    db_path = codex_home / "state_5.sqlite"
    idx_path = codex_home / "session_index.jsonl"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT)")
        idx_lines = []
        for tid, rpath, title in threads:
            db.execute("INSERT OR REPLACE INTO threads (id, rollout_path, title) VALUES (?, ?, ?)", (tid, str(rpath), title))
            idx_lines.append(json.dumps({"id": tid, "thread_name": title, "updated_at": "2026-12-31T00:00:00Z"}, ensure_ascii=False))
        db.commit()
    idx_path.write_text("\n".join(idx_lines) + "\n", encoding="utf-8")


class _RealSwiftMcpFixture:
    """用真实编译 Swift 二进制承载全部桌面状态与真实权威存储的隔离测试夹具。"""

    def __init__(self, root: Path, gui_bin: Path) -> None:
        self.root = root
        self.gui_bin = gui_bin
        self.home = root / "home"
        self.syn_home = self.home / ".agent-synapse"
        self.codex_home = self.home / ".codex"
        self.agy_root = self.home / ".gemini" / "antigravity"
        self.agy_brain = self.agy_root / "brain"
        self.notify_sink = root / "notifications.jsonl"
        self.state_file = root / "swift_host_state.json"

        self.home.mkdir(parents=True, exist_ok=True)
        self.syn_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)

        self.codex_caller = "019f0001-0000-7000-8000-000000000d53"
        self.codex_target = "ee000003-0000-8000-8000-000000000e64"
        self.agy_orig = "a0000000-0000-4000-8000-000000000001"
        self.agy_target = "ee000002-0000-4000-8000-000000000336"
        self.agy_target_b2 = "ee000002-0000-4000-8000-000000000337"
        self.agy_third = "ee000005-0000-5000-8000-000000000447"

        # Codex threads + session_index.jsonl
        codex_threads: list[tuple[str, Path, str]] = []
        for cid, ctitle in ((self.codex_caller, "CodexCaller"), (self.codex_target, "CodexTargetB")):
            rpath = self.codex_home / "sessions" / f"rollout-{cid}.jsonl"
            rpath.write_text(json.dumps({"type": "session_meta", "payload": {"id": cid}}) + "\n", encoding="utf-8")
            codex_threads.append((cid, rpath, ctitle))
        _init_codex_env(self.codex_home, codex_threads)
        self.codex_target_rollout = self.codex_home / "sessions" / f"rollout-{self.codex_target}.jsonl"

        # AGY transcripts + conversation_summaries.db
        agy_map = {
            self.agy_orig: "OrigA",
            self.agy_target: "AgentSynapse",
            self.agy_target_b2: "SessionB2",
            self.agy_third: "ThirdC",
        }
        self.agy_transcripts: dict[str, Path] = {}
        for sid, title in agy_map.items():
            tdir = self.agy_brain / sid / ".system_generated" / "logs"
            tdir.mkdir(parents=True, exist_ok=True)
            tfile = tdir / "transcript_full.jsonl"
            _append_agy_user(tfile, 10, f"init-{title}")
            self.agy_transcripts[title] = tfile
        _init_agy_summaries_db(self.agy_root, agy_map)

        # Synapse config: app routing for agy & codex
        (self.syn_home / "config.json").write_text(json.dumps({
            "agentWakeModes": {"agy": "app", "codex": "app"},
            "agentApps": {"agy": "Antigravity", "codex": "ChatGPT"},
            "minIdleSeconds": 0.0,
            "idleTimeoutSeconds": 2.0,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.reset_host_state()

        self.env = os.environ.copy()
        self.env.update({
            "HOME": str(self.home),
            "SYNAPSE_HOME": str(self.syn_home),
            "CODEX_HOME": str(self.codex_home),
            "AGY_BRAIN_DIR": str(self.agy_brain),
            "SYNAPSE_GUI_BIN": str(self.gui_bin),
            "SYNAPSE_R15FIX_STATE": str(self.state_file),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
            "SYNAPSE_SETTLE_SECONDS": "0.05",
            "SYNAPSE_RECEIPT_TIMEOUT": "0.35",
            "SYNAPSE_DELIVER_WAIT_BACKOFF": "0.08,0.12,0.18,0.25",
            "PYTHONPATH": str(REPO_ROOT),
        })

    def default_state(self) -> dict[str, Any]:
        return {
            "frontmostApp": "OtherApp",
            "clipboard": "USER_ORIGINAL_CLIPBOARD_R15FIX",
            "apps": {
                "Antigravity": {
                    "appName": "Antigravity",
                    "isHidden": False,
                    "route": "sky",
                    "midflightAction": None,
                    "blockRestoreSwitch": False,
                    "windows": [
                        {
                            "title": "OrigA - Antigravity",
                            "webTitle": "OrigA - Antigravity",
                            "hasSidebar": True,
                            "sidebarRows": [
                                {"label": "OrigA", "selected": True},
                                {"label": "AgentSynapse", "selected": False},
                                {"label": "SessionB2", "selected": False},
                                {"label": "ThirdC", "selected": False},
                            ],
                            "currentSession": "OrigA",
                            "draftsBySession": {"OrigA": "", "AgentSynapse": "", "SessionB2": "", "ThirdC": ""},
                            "attachmentsBySession": {},
                            "hideComposerForSessions": [],
                            "useSelectionFlag": True,
                            "useTitleUpdate": True,
                            "useWebTitleOnly": False,
                            "minimized": False,
                        }
                    ],
                },
                "ChatGPT": {
                    "appName": "ChatGPT",
                    "isHidden": False,
                    "route": "sky",
                    "midflightAction": None,
                    "blockRestoreSwitch": False,
                    "windows": [
                        {
                            "title": "Computer Use Controls",
                            "webTitle": None,
                            "hasSidebar": False,
                            "sidebarRows": [],
                            "currentSession": "",
                            "draftsBySession": {},
                            "attachmentsBySession": {},
                            "hideComposerForSessions": [],
                            "useSelectionFlag": False,
                            "useTitleUpdate": False,
                            "useWebTitleOnly": False,
                            "minimized": False,
                        },
                        {
                            "title": "ChatGPT",
                            "webTitle": "OrigCodexA",
                            "hasSidebar": True,
                            "sidebarRows": [
                                {"label": "OrigCodexA", "selected": False},
                                {"label": "CodexTargetB", "selected": False},
                                {"label": "ThirdC", "selected": False},
                            ],
                            "currentSession": "OrigCodexA",
                            "draftsBySession": {"OrigCodexA": "", "CodexTargetB": "", "ThirdC": ""},
                            "attachmentsBySession": {},
                            "hideComposerForSessions": [],
                            "useSelectionFlag": False,
                            "useTitleUpdate": True,
                            "useWebTitleOnly": True,
                            "minimized": False,
                        },
                    ],
                },
            },
            "transcriptPathsBySession": {k: str(v) for k, v in self.agy_transcripts.items()},
            "codexRolloutPathsBySession": {"CodexTargetB": str(self.codex_target_rollout)},
            "agyNextStepBySession": {"OrigA": 11, "AgentSynapse": 11, "SessionB2": 11, "ThirdC": 11},
            "writesBySession": {"OrigA": 0, "AgentSynapse": 0, "SessionB2": 0, "ThirdC": 0, "CodexTargetB": 0},
            "focusCallsTotal": 0,
            "clipboardReadsTotal": 0,
            "clipboardWritesTotal": 0,
            "pressCountTotal": 0,
            "skyClickCountTotal": 0,
            "lastSwitchReport": None,
            "lastActionDetail": None,
            "forbiddenOps": [],
            "switchTimeline": [],
        }

    def reset_host_state(self, mutator=None) -> dict[str, Any]:
        prev_steps: dict[str, int] = {}
        if self.state_file.is_file():
            try:
                prev_steps = dict(self.read_state().get("agyNextStepBySession") or {})
            except Exception:
                prev_steps = {}
        st = self.default_state()
        for k, v in prev_steps.items():
            if isinstance(v, int) and v > st["agyNextStepBySession"].get(k, 0):
                st["agyNextStepBySession"][k] = v
        if mutator is not None:
            mutator(st)
        self.write_state(st)
        return st

    def write_state(self, data: dict[str, Any]) -> None:
        tmp = self.state_file.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def mutate_state(self, fn) -> dict[str, Any]:
        st = self.read_state()
        fn(st)
        self.write_state(st)
        return st


class TestR15FixBgSessionSwitchWithRealSwiftAndMCP(unittest.TestCase):
    """真实编译 Swift 引擎 + 生产 MCP 组合端到端回归套件。"""

    _bin_dir: tempfile.TemporaryDirectory[str]
    _gui_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._bin_dir = tempfile.TemporaryDirectory(prefix="synapse-r15fix-swiftbin-")
        try:
            cls._gui_bin = _compile_real_swift_harness(Path(cls._bin_dir.name))
        except Exception:
            cls._bin_dir.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls._bin_dir.cleanup()

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r15fix-mcp-")
        self.fx = _RealSwiftMcpFixture(Path(self._td.name), self._gui_bin)
        self._orig_env = os.environ.copy()
        os.environ.update(self.fx.env)

    def tearDown(self) -> None:
        d_root = self.fx.syn_home / "dispatches"
        if d_root.is_dir():
            for sub in d_root.iterdir():
                if sub.is_dir() and (sub / "pending_delivery.json").is_file():
                    try:
                        bus.cancel_task(sub.name)
                    except Exception:
                        pass
        time.sleep(0.12)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._td.cleanup()

    def test_01_foreground_host_never_switches_waits_and_recovers_inline_via_real_swift_mcp(self) -> None:
        """前台目标宿主：即便原会话唯一可恢复且目标行可见，绝不自动切会话；进入 waiting_target，自然切回后单次投递并 inline 取终答。"""
        self.fx.mutate_state(lambda s: s.__setitem__("frontmostApp", "Antigravity"))
        client = _McpStdioClient(self.fx.env)
        try:
            cx = f"codex:{self.fx.codex_caller}"
            ag = f"agy:{self.fx.agy_target}"
            prompt = "R15fix 前台禁切与自然恢复闭环测试"

            prep = client.call_tool("synapse_prepare", {
                "from": cx, "to": ag, "prompt": prompt, "returnVia": "inline", "noFlash": True,
            })
            self.assertFalse(prep["isError"], prep)
            tid = prep["data"]["task"]

            sent = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep["data"]["marker"] + prompt,
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertFalse(sent["isError"], sent)
            sdata = sent["data"]
            self.assertEqual(sdata["task"], tid)
            self.assertEqual(sdata["status"], "waiting_target")
            self.assertEqual(sdata["deliveryState"], "waiting_target")
            self.assertEqual(sdata["recoveryState"], "waiting_session_match")
            self.assertEqual(sdata["waitReason"], "preflight_session_not_matched")

            # 核实真实 Swift 引擎拦截原因为 blocked_foreground 且零按压/零点击/零写入/OrigA 保持选中
            st_mid = self.fx.read_state()
            self.assertEqual(st_mid["apps"]["Antigravity"]["windows"][0]["currentSession"], "OrigA")
            self.assertEqual(st_mid["pressCountTotal"], 0)
            self.assertEqual(st_mid["skyClickCountTotal"], 0)
            self.assertEqual(st_mid["writesBySession"]["OrigA"], 0)
            self.assertEqual(st_mid["writesBySession"]["AgentSynapse"], 0)
            self.assertEqual(st_mid["lastSwitchReport"]["switchDecision"], "blocked_foreground")
            self.assertEqual(st_mid["focusCallsTotal"], 0)
            self.assertEqual(st_mid["clipboardWritesTotal"], 0)

            # 用户自然切到目标会话 AgentSynapse -> 后台等待进程自动单次交付并 confirm -> 写终答 -> inline 取回
            def _user_switches_and_replies() -> None:
                time.sleep(0.15)
                def _sel(st: dict[str, Any]) -> None:
                    w = st["apps"]["Antigravity"]["windows"][0]
                    w["currentSession"] = "AgentSynapse"
                    w["title"] = "AgentSynapse - Antigravity"
                    w["webTitle"] = "AgentSynapse - Antigravity"
                    for r in w["sidebarRows"]:
                        r["selected"] = (r["label"] == "AgentSynapse")
                self.fx.mutate_state(_sel)
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    cur = self.fx.read_state()
                    if cur["writesBySession"]["AgentSynapse"] >= 1:
                        _append_agy_reply(
                            self.fx.agy_transcripts["AgentSynapse"],
                            cur["agyNextStepBySession"]["AgentSynapse"],
                            "R15FIX_FG_NATURAL_RECOVER_OK",
                        )
                        return
                    time.sleep(0.03)

            drv = threading.Thread(target=_user_switches_and_replies, daemon=True)
            drv.start()
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 8})
            drv.join(timeout=5.0)
            self.assertFalse(res["isError"], res)
            self.assertEqual(res["data"]["text"], "R15FIX_FG_NATURAL_RECOVER_OK")
            self.assertEqual(res["data"]["deliveryState"], "returned_inline")

            st_end = self.fx.read_state()
            self.assertEqual(st_end["writesBySession"]["AgentSynapse"], 1)
            self.assertEqual(st_end["writesBySession"]["OrigA"], 0)
            self.assertEqual(st_end["pressCountTotal"], 0)
            self.assertEqual(st_end["focusCallsTotal"], 0)
            self.assertEqual(st_end["clipboard"], "USER_ORIGINAL_CLIPBOARD_R15FIX")
        finally:
            client.close()

    def test_02_background_restorable_temp_switch_deliver_and_restore_original_for_agy_and_chatgpt(self) -> None:
        """后台目标宿主（Antigravity 选择态 + ChatGPT WebArea 标题态多窗）：临时切 B 投递核验实收后自动恢复原会话 A 并核实恢复。"""
        client = _McpStdioClient(self.fx.env)
        try:
            # 1) Antigravity（显式 --window AgentSynapse，窗口原显示 OrigA - Antigravity）
            cx = f"codex:{self.fx.codex_caller}"
            ag = f"agy:{self.fx.agy_target}"
            prep = client.call_tool("synapse_prepare", {
                "from": cx, "to": ag, "prompt": "AGY后台临时切换并恢复原会话", "returnVia": "inline", "noFlash": True,
            })
            self.assertFalse(prep["isError"], prep)
            tid = prep["data"]["task"]
            sent = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep["data"]["marker"] + "AGY后台临时切换并恢复原会话",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertFalse(sent["isError"], sent)
            self.assertEqual(sent["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(sent["data"]["receiptVerified"])
            self.assertEqual(sent["data"]["status"], "woken")

            st_agy = self.fx.read_state()
            w_agy = st_agy["apps"]["Antigravity"]["windows"][0]
            self.assertEqual(w_agy["currentSession"], "OrigA")
            self.assertTrue(next(r["selected"] for r in w_agy["sidebarRows"] if r["label"] == "OrigA"))
            self.assertFalse(next(r["selected"] for r in w_agy["sidebarRows"] if r["label"] == "AgentSynapse"))
            self.assertEqual(st_agy["writesBySession"]["AgentSynapse"], 1)
            self.assertEqual(st_agy["writesBySession"]["OrigA"], 0)
            self.assertTrue(st_agy["lastSwitchReport"]["sessionSwitched"])
            self.assertTrue(st_agy["lastSwitchReport"]["originalSessionRestored"])
            self.assertTrue(st_agy["lastSwitchReport"]["restoreVerified"])
            self.assertEqual(st_agy["lastSwitchReport"]["originalSessionLabel"], "OrigA")
            self.assertEqual(st_agy["lastSwitchReport"]["switchDecision"], "switched_and_restored_verified")
            self.assertEqual(st_agy["focusCallsTotal"], 0)
            self.assertEqual(st_agy["clipboardReadsTotal"], 0)
            self.assertEqual(st_agy["clipboardWritesTotal"], 0)
            self.assertEqual(
                st_agy["switchTimeline"],
                ["Antigravity:switch:AgentSynapse", "Antigravity:submit:AgentSynapse", "Antigravity:switch:OrigA"],
            )

            # 确认 confirm + inline 终答链路完全打通
            conf = client.call_tool("synapse_confirm", {"task": tid, "from": cx})
            self.assertEqual(conf["data"]["status"], "watching")
            _append_agy_reply(self.fx.agy_transcripts["AgentSynapse"], 12, "BG_TEMP_SWITCH_INLINE_DONE")
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 2.0})
            self.assertEqual(res["data"]["text"], "BG_TEMP_SWITCH_INLINE_DONE")

            # 2) ChatGPT 多窗（浮窗 + 主窗 AXWebArea=OrigCodexA，无 AXSelected 标志）单向 send
            sent_cx = client.call_tool("synapse_send", {
                "from": ag, "to": f"codex:{self.fx.codex_target}",
                "text": "ChatGPT 后台临时切换投递并恢复原会话",
                "mode": "app", "app": "ChatGPT", "noFlash": True,
            })
            self.assertFalse(sent_cx["isError"], sent_cx)
            self.assertEqual(sent_cx["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(sent_cx["data"]["receiptVerified"])

            st_cx = self.fx.read_state()
            w_cx = st_cx["apps"]["ChatGPT"]["windows"][1]
            self.assertEqual(w_cx["currentSession"], "OrigCodexA")
            self.assertEqual(w_cx["webTitle"], "OrigCodexA")
            self.assertEqual(st_cx["writesBySession"]["CodexTargetB"], 1)
            self.assertTrue(st_cx["lastSwitchReport"]["sessionSwitched"])
            self.assertTrue(st_cx["lastSwitchReport"]["originalSessionRestored"])
            self.assertTrue(st_cx["lastSwitchReport"]["restoreVerified"])
            self.assertEqual(st_cx["lastSwitchReport"]["originalSessionLabel"], "OrigCodexA")
            self.assertEqual(st_cx["focusCallsTotal"], 0)
            self.assertEqual(st_cx["clipboardWritesTotal"], 0)
        finally:
            client.close()

    def test_03_background_unrestorable_original_or_draft_in_a_waits_without_switching(self) -> None:
        """后台但原会话不可识别、同名歧义、或原会话含草稿/附件时：绝不切走，进入安全等待 waiting_target。"""
        client = _McpStdioClient(self.fx.env)
        try:
            cx = f"codex:{self.fx.codex_caller}"
            ag = f"agy:{self.fx.agy_target}"

            # 3a) 当前停留在首页 Home（不在侧栏 -> 不可恢复）
            def _set_home(st: dict[str, Any]) -> None:
                w = st["apps"]["Antigravity"]["windows"][0]
                w["currentSession"] = "Home"
                w["title"] = "Home - Antigravity"
                w["webTitle"] = "Home - Antigravity"
                for r in w["sidebarRows"]:
                    r["selected"] = False
            self.fx.reset_host_state(_set_home)
            r_home = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "home-unrestorable",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_home["data"]["deliveryState"], "waiting_target")
            self.assertEqual(r_home["data"]["waitReason"], "preflight_session_not_matched")
            st1 = self.fx.read_state()
            self.assertEqual(st1["pressCountTotal"], 0)
            self.assertTrue(st1["lastSwitchReport"]["switchDecision"].startswith("blocked_original_unidentifiable:"))
            client.call_tool("synapse_cancel", {"task": r_home["data"]["task"]})

            # 3b) 原会话 OrigA 含有未发草稿 -> 零切走、草稿完好、进入等待
            def _set_draft_a(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["windows"][0]["draftsBySession"]["OrigA"] = "用户正在写的重要草稿"
            self.fx.reset_host_state(_set_draft_a)
            r_draft = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "draft-in-a-blocks-switch",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_draft["data"]["deliveryState"], "waiting_target")
            st2 = self.fx.read_state()
            self.assertEqual(st2["pressCountTotal"], 0)
            self.assertEqual(st2["apps"]["Antigravity"]["windows"][0]["draftsBySession"]["OrigA"], "用户正在写的重要草稿")
            self.assertEqual(st2["lastSwitchReport"]["switchDecision"], "blocked_draft_or_attachment")
            client.call_tool("synapse_cancel", {"task": r_draft["data"]["task"]})

            # 3c) 原会话 OrigA 存在两条同名侧栏行 -> 歧义拒绝，零切走
            def _set_dup_orig(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["windows"][0]["sidebarRows"].append({"label": "OrigA", "selected": False})
            self.fx.reset_host_state(_set_dup_orig)
            r_dup = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "dup-orig-blocks-switch",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_dup["data"]["deliveryState"], "waiting_target")
            st3 = self.fx.read_state()
            self.assertEqual(st3["pressCountTotal"], 0)
            self.assertTrue(st3["lastSwitchReport"]["switchDecision"].startswith("blocked_original_ambiguous:"))
            client.call_tool("synapse_cancel", {"task": r_dup["data"]["task"]})
        finally:
            client.close()

    def test_04_explicit_window_invalid_vs_offpage_session_vs_ambiguous_in_real_mcp(self) -> None:
        """显式窗口消歧：无效窗口返回 window_title_not_matched 不等待；目标会话滚出侧栏返回 preflight_session_not_matched 进入等待；双窗同名返回 ambiguous_window_title 不等待。"""
        client = _McpStdioClient(self.fx.env)
        try:
            cx = f"codex:{self.fx.codex_caller}"
            ag = f"agy:{self.fx.agy_target}"

            # 4a) 显式无关/无效窗口标题（即使侧栏含 AgentSynapse）-> window_title_not_matched，绝不进入 waiting_target
            self.fx.reset_host_state()
            r_inv = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "invalid-window-check",
                "mode": "app", "window": "NoSuchWorkspaceWindowXYZ", "noFlash": True,
            })
            self.assertEqual(r_inv["data"]["deliveryState"], "deferred")
            self.assertEqual(r_inv["data"]["receiptDetail"], "window_title_not_matched")
            self.assertNotIn("waitStartedAt", r_inv["data"])
            self.assertEqual(self.fx.read_state()["pressCountTotal"], 0)

            # 4b) 显式 window="AgentSynapse" 但该行当前滚出可见侧栏 -> preflight_session_not_matched，进入安全等待
            def _scroll_out(st: dict[str, Any]) -> None:
                w = st["apps"]["Antigravity"]["windows"][0]
                w["sidebarRows"] = [r for r in w["sidebarRows"] if r["label"] != "AgentSynapse"]
            self.fx.reset_host_state(_scroll_out)
            r_off = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "scrolled-out-wait",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_off["data"]["deliveryState"], "waiting_target")
            self.assertEqual(r_off["data"]["waitReason"], "preflight_session_not_matched")
            self.assertEqual(self.fx.read_state()["pressCountTotal"], 0)
            client.call_tool("synapse_cancel", {"task": r_off["data"]["task"]})

            # 4c) 两个窗口侧栏都含 AgentSynapse -> ambiguous_window_title，绝不进入 waiting_target
            def _dup_win(st: dict[str, Any]) -> None:
                w0 = json.loads(json.dumps(st["apps"]["Antigravity"]["windows"][0]))
                st["apps"]["Antigravity"]["windows"].append(w0)
            self.fx.reset_host_state(_dup_win)
            r_amb = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "ambiguous-two-wins",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_amb["data"]["deliveryState"], "deferred")
            self.assertEqual(r_amb["data"]["receiptDetail"], "ambiguous_window_title")
            self.assertNotIn("waitStartedAt", r_amb["data"])
            self.assertEqual(self.fx.read_state()["pressCountTotal"], 0)
        finally:
            client.close()

    def test_05_midflight_takeover_third_session_c_and_draft_abort_restore_via_real_mcp(self) -> None:
        """每步复核：切回 A 前出现第三会话 C / 目标转前台 / 新草稿，或写前目标 B 有草稿/转前台时，严格中止、绝不覆盖或抢回。"""
        client = _McpStdioClient(self.fx.env)
        try:
            cx = f"codex:{self.fx.codex_caller}"
            ag = f"agy:{self.fx.agy_target}"

            def _mf_during(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["midflightAction"] = "third_session_while_clearing"
            self.fx.reset_host_state(_mf_during)
            during = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "takeover-during-first-empty",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })["data"]
            self.assertEqual(during["deliveryState"], "submitted_unconfirmed")
            self.assertFalse(during["receiptVerified"])
            self.assertFalse(during["autoResendAllowed"])
            state = self.fx.read_state()
            self.assertEqual(state["apps"]["Antigravity"]["windows"][0]["currentSession"], "ThirdC")
            self.assertFalse(state["lastSwitchReport"]["originalSessionRestored"])

            # 5a) 提交清空后、切回 A 前用户选了第三会话 C -> 实收仍核验成功（不重发），绝不把 C 抢回 OrigA
            def _mf_third(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["midflightAction"] = "third_session_before_restore"
            self.fx.reset_host_state(_mf_third)
            r_c = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "third-session-before-restore",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_c["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(r_c["data"]["receiptVerified"])
            st_c = self.fx.read_state()
            self.assertEqual(st_c["apps"]["Antigravity"]["windows"][0]["currentSession"], "ThirdC")
            self.assertFalse(st_c["lastSwitchReport"]["originalSessionRestored"])
            self.assertEqual(st_c["lastSwitchReport"]["restoreDetail"], "restore_aborted_third_session_selected")
            self.assertEqual(st_c["writesBySession"]["AgentSynapse"], 1)

            # 5b) 提交清空后、切回 A 前用户在新输入框键入草稿 -> 保留草稿不切走
            def _mf_draft(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["midflightAction"] = "draft_before_restore"
            self.fx.reset_host_state(_mf_draft)
            r_d = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "new-draft-before-restore",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_d["data"]["deliveryState"], "delivered_verified")
            st_d = self.fx.read_state()
            self.assertEqual(st_d["apps"]["Antigravity"]["windows"][0]["draftsBySession"]["AgentSynapse"], "用户提交后刚输入的新草稿")
            self.assertFalse(st_d["lastSwitchReport"]["originalSessionRestored"])
            self.assertEqual(st_d["lastSwitchReport"]["restoreDetail"], "restore_aborted_draft_or_attachment_present")

            # 5c) 切到 B 后发现目标 B 已有草稿 -> 0 写、B 草稿完好、安全止步，MCP 进入 waiting_draft_clear
            def _b_has_draft(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["windows"][0]["draftsBySession"]["AgentSynapse"] = "目标B已有未发草稿"
            self.fx.reset_host_state(_b_has_draft)
            r_bd = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "should-not-write-over-b-draft",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_bd["data"]["deliveryState"], "waiting_target")
            self.assertEqual(r_bd["data"]["recoveryState"], "waiting_draft_clear")
            st_bd = self.fx.read_state()
            self.assertEqual(st_bd["writesBySession"]["AgentSynapse"], 0)
            self.assertEqual(st_bd["apps"]["Antigravity"]["windows"][0]["draftsBySession"]["AgentSynapse"], "目标B已有未发草稿")
            client.call_tool("synapse_cancel", {"task": r_bd["data"]["task"]})

            # 5d) 切到 B 后、写前用户切入前台 -> deferred_busy 0 写，严禁抢回 OrigA
            def _mf_fg(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["midflightAction"] = "fg_after_switch_before_write"
            self.fx.reset_host_state(_mf_fg)
            r_fg = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "fg-after-switch-no-write",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_fg["data"]["deliveryState"], "waiting_target")
            self.assertEqual(r_fg["data"]["recoveryState"], "waiting_target_idle")
            st_fg = self.fx.read_state()
            self.assertEqual(st_fg["writesBySession"]["AgentSynapse"], 0)
            self.assertEqual(st_fg["apps"]["Antigravity"]["windows"][0]["currentSession"], "AgentSynapse")
            self.assertEqual(st_fg["lastSwitchReport"]["restoreDetail"], "restore_aborted_target_frontmost")
            client.call_tool("synapse_cancel", {"task": r_fg["data"]["task"]})
        finally:
            client.close()

    def test_06_failure_on_b_restores_original_a_and_cancel_prevents_late_switch(self) -> None:
        """失败路径（B 无输入框）自动恢复原会话 A 并核实恢复；等待期间取消后绝不迟切或迟发。"""
        client = _McpStdioClient(self.fx.env)
        try:
            cx = f"codex:{self.fx.codex_caller}"
            ag = f"agy:{self.fx.agy_target}"

            # 6a) 切到 B 后 B 无输入框 -> 0 写、自动切回 OrigA 并核实恢复
            def _hide_comp_b(st: dict[str, Any]) -> None:
                st["apps"]["Antigravity"]["windows"][0]["hideComposerForSessions"] = ["AgentSynapse"]
            self.fx.reset_host_state(_hide_comp_b)
            r_nc = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "no-composer-on-b",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_nc["data"]["deliveryState"], "deferred")
            self.assertEqual(r_nc["data"]["receiptDetail"], "no_composer_found")
            st_nc = self.fx.read_state()
            self.assertEqual(st_nc["apps"]["Antigravity"]["windows"][0]["currentSession"], "OrigA")
            self.assertTrue(st_nc["lastSwitchReport"]["sessionSwitched"])
            self.assertTrue(st_nc["lastSwitchReport"]["originalSessionRestored"])
            self.assertTrue(st_nc["lastSwitchReport"]["restoreVerified"])
            self.assertEqual(st_nc["writesBySession"]["AgentSynapse"], 0)

            # 6b) 前台等待期间取消 -> 随后目标退到后台也不得迟切或迟发
            self.fx.reset_host_state(lambda s: s.__setitem__("frontmostApp", "Antigravity"))
            r_w = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "cancel-before-bg",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_w["data"]["deliveryState"], "waiting_target")
            cid = r_w["data"]["task"]
            c_res = client.call_tool("synapse_cancel", {"task": cid})
            self.assertEqual(c_res["data"]["status"], "cancelled")
            self.fx.mutate_state(lambda s: s.__setitem__("frontmostApp", "OtherApp"))
            time.sleep(0.35)
            st_after = self.fx.read_state()
            self.assertEqual(st_after["writesBySession"]["AgentSynapse"], 0)
            self.assertEqual(st_after["pressCountTotal"], 0)
        finally:
            client.close()

    def test_07_coldstart_never_auto_switches_and_jump_session_remains_functional(self) -> None:
        """冷启动准备全程只读不代切；用户主动 jump-session 保持正常切到目标并停留在目标页。"""
        # 7a) 冷启动落在 Home 页，即便传入 allowSidebarSwitch=true 也绝不代切
        def _set_home(st: dict[str, Any]) -> None:
            w = st["apps"]["Antigravity"]["windows"][0]
            w["currentSession"] = "Home"
            w["title"] = "Antigravity"
            w["webTitle"] = "Antigravity"
            for r in w["sidebarRows"]:
                r["selected"] = False
        self.fx.reset_host_state(_set_home)
        p_cold = subprocess.run(
            [str(self._gui_bin), "launch-prep", "--app", "Antigravity", "--session", "AgentSynapse"],
            capture_output=True, text=True, env=self.fx.env,
        )
        cold_out = json.loads(p_cold.stdout)
        self.assertFalse(cold_out["ok"])
        self.assertEqual(cold_out["detail"], "preflight_session_not_matched")
        self.assertFalse(cold_out["sessionSwitched"])
        self.assertEqual(self.fx.read_state()["pressCountTotal"], 0)

        # 7b) 用户主动 jump-session 正常切换到 AgentSynapse 并停留在目标页（不恢复 OrigA）
        self.fx.reset_host_state()
        p_jump = subprocess.run(
            [str(self._gui_bin), "jump-session", "--app", "Antigravity", "--session", "AgentSynapse"],
            capture_output=True, text=True, env=self.fx.env,
        )
        jump_out = json.loads(p_jump.stdout)
        self.assertTrue(jump_out["ok"], jump_out)
        self.assertEqual(jump_out["detail"], "ax_pressed_sidebar_session")
        st_j = self.fx.read_state()
        self.assertEqual(st_j["apps"]["Antigravity"]["windows"][0]["currentSession"], "AgentSynapse")
        self.assertEqual(st_j["pressCountTotal"], 1)

    def test_08_concurrent_two_mcp_sends_to_different_sessions_no_cross_switch(self) -> None:
        """并发两单经两个独立 MCP 客户端同时投递同一后台宿主的不同会话（AgentSynapse 与 SessionB2），确保串行无切串、各自实收 1 次、终态核实回到 OrigA。"""
        self.fx.reset_host_state()
        c1 = _McpStdioClient(self.fx.env)
        c2 = _McpStdioClient(self.fx.env)
        try:
            cx = f"codex:{self.fx.codex_caller}"
            ag1 = f"agy:{self.fx.agy_target}"
            ag2 = f"agy:{self.fx.agy_target_b2}"
            out1: dict[str, Any] = {}
            out2: dict[str, Any] = {}
            barrier = threading.Barrier(2)

            def _run1() -> None:
                barrier.wait()
                out1["res"] = c1.call_tool("synapse_send", {
                    "from": cx, "to": ag1, "text": "concurrent-order-1-to-AgentSynapse",
                    "mode": "app", "window": "AgentSynapse", "noFlash": True,
                })

            def _run2() -> None:
                barrier.wait()
                out2["res"] = c2.call_tool("synapse_send", {
                    "from": cx, "to": ag2, "text": "concurrent-order-2-to-SessionB2",
                    "mode": "app", "window": "SessionB2", "noFlash": True,
                })

            t1 = threading.Thread(target=_run1)
            t2 = threading.Thread(target=_run2)
            t1.start(); t2.start()
            t1.join(timeout=15); t2.join(timeout=15)

            self.assertEqual(out1["res"]["data"]["deliveryState"], "delivered_verified", out1)
            self.assertTrue(out1["res"]["data"]["receiptVerified"], out1)
            self.assertEqual(out2["res"]["data"]["deliveryState"], "delivered_verified", out2)
            self.assertTrue(out2["res"]["data"]["receiptVerified"], out2)

            st_end = self.fx.read_state()
            self.assertEqual(st_end["writesBySession"]["AgentSynapse"], 1)
            self.assertEqual(st_end["writesBySession"]["SessionB2"], 1)
            self.assertEqual(st_end["writesBySession"]["OrigA"], 0)
            self.assertEqual(st_end["apps"]["Antigravity"]["windows"][0]["currentSession"], "OrigA")
            self.assertEqual(st_end["focusCallsTotal"], 0)
            self.assertEqual(st_end["clipboardWritesTotal"], 0)
            # 验证两个事务严格成对串行（绝不出现 switch:B1 -> switch:B2 的交叉切串）
            tl = st_end["switchTimeline"]
            self.assertEqual(len(tl), 6, tl)
            self.assertEqual(tl[2], "Antigravity:switch:OrigA", tl)
            self.assertEqual(tl[5], "Antigravity:switch:OrigA", tl)
            self.assertNotEqual(tl[0], tl[3], tl)

            # 核对真实 AGY transcript 各自仅含本单正文，绝无串单
            t1_text = self.fx.agy_transcripts["AgentSynapse"].read_text(encoding="utf-8")
            t2_text = self.fx.agy_transcripts["SessionB2"].read_text(encoding="utf-8")
            ta_text = self.fx.agy_transcripts["OrigA"].read_text(encoding="utf-8")
            self.assertIn("concurrent-order-1-to-AgentSynapse", t1_text)
            self.assertNotIn("concurrent-order-2-to-SessionB2", t1_text)
            self.assertIn("concurrent-order-2-to-SessionB2", t2_text)
            self.assertNotIn("concurrent-order-1-to-AgentSynapse", t2_text)
            self.assertNotIn("concurrent-order-", ta_text)
        finally:
            c1.close()
            c2.close()


if __name__ == "__main__":
    unittest.main()
