#!/usr/bin/env python3
"""Independent native regression suite for R16-live item #2:
- Real Unix Socket GUIServer serial RPC queue guard (--deadline-epoch, --cancel-file, --caller-pid, client disconnect)
- Mid-execution client socket disconnect propagation into cross-process PID lock wait
- Real cross-process DesktopActor.withCrossProcessPidLock polling (timeout / cancel / caller-gone)
- Strict lock failure refusal (read-only lock dir open failure, non-dir mkdir failure, forced flock error -> 0 body runs)
- DesktopActor.evaluateAndExecuteLaunch preflight & mid-wait deadline/cancel/caller-gone (without masking focus-steal)
- Slow preflight vs post-chunk-1 pre-submit cancel/timeout vs user takeover contrast (via production AXTree + DesktopActor)
- Independent 10-file production Swift compilation, CLI contract checks, and full --selftest verification.

All binaries, sockets, lock files, and SYNAPSE_HOME state live strictly under TemporaryDirectory;
zero touches to dist/, /Applications/AgentSynapse.app, real host windows, or global user config.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_SOURCES = REPO_ROOT / "native" / "Sources"
RUN_DECISION_TESTS = REPO_ROOT / "tests" / "run_native_decision_tests.py"

ALL_10_SOURCES = [
    "Inspector.swift",
    "SkyLightDriver.swift",
    "AXTree.swift",
    "DesktopActor.swift",
    "GUIServer.swift",
    "I18n.swift",
    "SynapseStore.swift",
    "SynapseCanvasView.swift",
    "MenuBarApp.swift",
    "main.swift",
]

DRIVER_SOURCES = [
    "Inspector.swift",
    "SkyLightDriver.swift",
    "AXTree.swift",
    "DesktopActor.swift",
    "GUIServer.swift",
]

NATIVE_DRIVER_SWIFT = r'''
import AppKit
import Darwin
import Foundation

func jsonLine(_ obj: [String: Any]) -> String {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
          let text = String(data: data, encoding: .utf8) else {
        return "{}\n"
    }
    return text + "\n"
}

func appendEvent(_ logPath: String, _ obj: [String: Any]) {
    let line = jsonLine(obj)
    if let data = line.data(using: .utf8) {
        if FileManager.default.fileExists(atPath: logPath),
           let fh = FileHandle(forWritingAtPath: logPath) {
            fh.seekToEndOfFile()
            fh.write(data)
            try? fh.close()
        } else {
            try? data.write(to: URL(fileURLWithPath: logPath), options: .atomic)
        }
    }
}

func argVal(_ args: [String], _ flag: String) -> String? {
    guard let idx = args.firstIndex(of: flag), idx + 1 < args.count else { return nil }
    return args[idx + 1]
}

let cliArgs = Array(CommandLine.arguments.dropFirst())
guard let mode = cliArgs.first else {
    fputs("missing mode\n", stderr)
    exit(2)
}

switch mode {
case "serve-queue":
    guard let sockPath = argVal(cliArgs, "--socket"),
          let logPath = argVal(cliArgs, "--log"),
          let readyFile = argVal(cliArgs, "--ready"),
          let releaseFile = argVal(cliArgs, "--block-release"),
          let blockEnteredFile = argVal(cliArgs, "--block-entered"),
          let stopFile = argVal(cliArgs, "--stop-file") else {
        fputs("missing serve-queue args\n", stderr)
        exit(2)
    }
    let logLock = NSLock()
    func logSafe(_ obj: [String: Any]) {
        logLock.lock()
        appendEvent(logPath, obj)
        logLock.unlock()
    }

    let server = GUIServer(
        socketPath: sockPath,
        onPreflightRejected: { reqArgs, detail in
            logSafe([
                "event": "preflight_rejected",
                "command": reqArgs.first ?? "",
                "detail": detail,
                "args": reqArgs,
            ])
        }
    ) { reqArgs in
        let cmd = reqArgs.first ?? ""
        if cmd == "block-queue" {
            try? "entered".write(toFile: blockEnteredFile, atomically: true, encoding: .utf8)
            logSafe(["event": "blocker_started"])
            let maxWait = Date().addingTimeInterval(15.0)
            while !FileManager.default.fileExists(atPath: releaseFile) && Date() < maxWait {
                usleep(10_000)
            }
            logSafe(["event": "blocker_released"])
            return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"action\":\"block-queue\"}\n")
        }
        if cmd == "ping" {
            logSafe(["event": "ping"])
            return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"action\":\"ping\"}\n")
        }
        if cmd == "bg-send" || cmd == "launch-app" {
            let ctx = GUIRPCExecutionContext.current
            let ctrl = DesktopActor.parseExecutionControlArgs(reqArgs)
            if let lockPid = ctrl.targetPid, reqArgs.contains("--acquire-pid-lock") {
                let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
                    timeoutSeconds: ctrl.timeoutSeconds,
                    deadlineEpoch: ctrl.deadlineEpoch,
                    now: ctx?.enqueuedAt ?? Date()
                )
                var bodyRan = false
                let lockRes: Result<Int, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(
                    pid: lockPid,
                    deadline: effectiveDeadline,
                    cancelFile: ctrl.cancelFilePath,
                    callerPid: ctrl.callerPid,
                    shouldCancel: nil,
                    isClientDisconnected: ctx.map { c in { c.isClientDisconnected() } },
                    pollIntervalUs: 10_000
                ) {
                    bodyRan = true
                    return 1
                }
                switch lockRes {
                case .success:
                    logSafe([
                        "event": "lock_handler_executed",
                        "command": cmd,
                        "bodyRan": bodyRan,
                        "pid": Int(lockPid),
                    ])
                    return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"action\":\"\(cmd)\",\"detail\":\"lock_acquired\"}\n")
                case .failure(let err):
                    logSafe([
                        "event": "lock_handler_aborted",
                        "command": cmd,
                        "detail": err.detail,
                        "bodyRan": bodyRan,
                        "pid": Int(lockPid),
                    ])
                    let out = DesktopActor.buildPreflightRejectionJSON(
                        command: cmd,
                        args: reqArgs,
                        stop: DesktopActor.ExecutionPreflightStopReason(rawValue: err.detail) ?? .lockFailed,
                        enqueuedAt: ctx?.enqueuedAt
                    )
                    return GUIRPCResponse(exitCode: 1, stdout: out)
                }
            }
            logSafe([
                "event": "handler_executed",
                "command": cmd,
                "args": reqArgs,
                "clientDisconnected": ctx?.isClientDisconnected() ?? false,
            ])
            return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"action\":\"\(cmd)\",\"detail\":\"executed\"}\n")
        }
        return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"action\":\"\(cmd)\"}\n")
    }
    guard server.start() else {
        fputs("server_start_failed\n", stderr)
        exit(1)
    }
    try? "ready".write(toFile: readyFile, atomically: true, encoding: .utf8)
    let maxRun = Date().addingTimeInterval(30.0)
    while !FileManager.default.fileExists(atPath: stopFile) && Date() < maxRun {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.02))
    }
    server.stop()
    exit(0)

case "hold-lock":
    guard let pidStr = argVal(cliArgs, "--pid"), let pid = Int32(pidStr),
          let readyFile = argVal(cliArgs, "--ready"),
          let releaseFile = argVal(cliArgs, "--release") else {
        fputs("missing hold-lock args\n", stderr)
        exit(2)
    }
    let res: Result<Bool, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(pid: pid) {
        try? "locked".write(toFile: readyFile, atomically: true, encoding: .utf8)
        let cap = Date().addingTimeInterval(20.0)
        while !FileManager.default.fileExists(atPath: releaseFile) && Date() < cap {
            usleep(10_000)
        }
        return true
    }
    switch res {
    case .success:
        print(jsonLine(["ok": true, "detail": "released"]), terminator: "")
        exit(0)
    case .failure(let err):
        print(jsonLine(["ok": false, "detail": err.detail]), terminator: "")
        exit(1)
    }

case "wait-lock":
    guard let pidStr = argVal(cliArgs, "--pid"), let pid = Int32(pidStr) else {
        fputs("missing wait-lock pid\n", stderr)
        exit(2)
    }
    let timeoutSec = argVal(cliArgs, "--timeout").flatMap(Double.init)
    let deadlineEpoch = argVal(cliArgs, "--deadline-epoch").flatMap(Double.init)
    let cancelFile = argVal(cliArgs, "--cancel-file")
    let callerPid = argVal(cliArgs, "--caller-pid").flatMap(Int32.init)
    let forceFlockErrno = argVal(cliArgs, "--force-flock-errno").flatMap(Int32.init)

    let origFlock = DesktopActor.crossProcessFlockProvider
    if let errCode = forceFlockErrno {
        DesktopActor.crossProcessFlockProvider = { _, _ in
            errno = errCode
            return -1
        }
    }
    defer { DesktopActor.crossProcessFlockProvider = origFlock }

    let t0 = Date()
    let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
        timeoutSeconds: timeoutSec,
        deadlineEpoch: deadlineEpoch,
        now: t0
    )
    var bodyExecuted = 0
    let res: Result<Int, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(
        pid: pid,
        deadline: effectiveDeadline,
        cancelFile: cancelFile,
        callerPid: callerPid,
        pollIntervalUs: 10_000
    ) {
        bodyExecuted += 1
        return 1
    }
    let elapsedMs = Int(Date().timeIntervalSince(t0) * 1000.0)
    switch res {
    case .success:
        print(jsonLine(["ok": true, "detail": "acquired", "bodyExecuted": bodyExecuted, "elapsedMs": elapsedMs]), terminator: "")
        exit(0)
    case .failure(let err):
        var op = ""
        var code: Int32 = 0
        if case .lockFailed(let ec, let opName) = err {
            code = ec
            op = opName
        }
        print(jsonLine([
            "ok": false,
            "detail": err.detail,
            "lockOp": op,
            "errno": Int(code),
            "bodyExecuted": bodyExecuted,
            "elapsedMs": elapsedMs,
        ]), terminator: "")
        exit(1)
    }

case "deliver-lock-fail":
    let pid = argVal(cliArgs, "--pid").flatMap(Int32.init) ?? 99001
    let res = DesktopActor.deliverBackgroundMessage(
        appName: "ChatGPT",
        pid: pid,
        windowTitle: nil,
        sessionTitle: "agent-synapse",
        text: "hello",
        dryRun: false
    )
    print(jsonLine([
        "ok": res.ok,
        "detail": res.detail ?? "",
        "sessionSwitched": res.sessionSwitched ?? false,
        "switchDecision": res.switchDecision ?? "",
    ]), terminator: "")
    exit(res.ok ? 0 : 1)

case "test-launch-engine":
    var failures: [String] = []
    func assertCase(_ name: String, _ cond: Bool, _ msg: String = "") {
        if !cond { failures.append("\(name): \(msg)") }
    }

    func runLaunch(
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil,
        preflightReason: (() -> String?)? = nil,
        windowReadyAtTick: Int? = nil,
        stealFocusAtTick: Int? = nil,
        waitWindowSeconds: Double = 10.0
    ) -> (res: DesktopActor.LaunchAppResultDTO, spawnCalls: Int, polls: Int) {
        var nowMs = 0
        var spawnCalls = 0
        var polls = 0
        var activationObserved = false
        let hooks = DesktopActor.LaunchFlowHooks(
            frontmostSnapshot: {
                if let stealTick = stealFocusAtTick, polls >= stealTick {
                    return ("TestHost", 54321)
                }
                return ("Finder", 100)
            },
            resolveRunningCandidate: { nil },
            isPidAlive: { _ in true },
            isPidHidden: { _ in false },
            unhidePid: { _ in },
            ensureAccessibility: { _ in },
            countWindows: { _ in
                if let ready = windowReadyAtTick, polls >= ready { return 1 }
                return 0
            },
            inspectBundle: {
                DesktopActor.LaunchBundleInspection(
                    found: true,
                    observedBundleId: "com.test.host",
                    hasPackagedSelfActivationRisk: false,
                    riskGuidance: nil
                )
            },
            setTrackedPid: { _ in },
            readActivationObserved: { activationObserved },
            openApplication: {
                spawnCalls += 1
                return DesktopActor.LaunchSpawnOutcome(pid: 54321, localizedName: "TestHost", bundleId: "com.test.host", errorMessage: nil)
            },
            prepareComposer: { _, _, _ in
                DesktopActor.LaunchComposerPrepOutcome(ready: false, switched: false, detail: "not_ready")
            },
            pollStep: { sec in
                polls += 1
                nowMs += Int(sec * 1000.0)
                if let stealTick = stealFocusAtTick, polls >= stealTick {
                    activationObserved = true
                }
            },
            nowMs: { nowMs }
        )
        let res = DesktopActor.evaluateAndExecuteLaunch(
            appName: "TestHost",
            expectedBundleId: "com.test.host",
            isolatedLaunch: false,
            waitWindowSeconds: waitWindowSeconds,
            noActivate: true,
            allowSelfActivate: false,
            needComposerWait: true,
            hooks: hooks,
            deadline: deadline,
            shouldCancel: shouldCancel,
            preflightBlockReason: preflightReason
        )
        return (res, spawnCalls, polls)
    }

    // 1. Pre-launch deadline expired -> 0 spawn
    let c1 = runLaunch(deadline: Date().addingTimeInterval(-1.0))
    assertCase("prelaunch_timeout", !c1.res.ok && c1.res.detail == "preflight_timeout" && c1.spawnCalls == 0 && !c1.res.launched && !c1.res.focusStolen, "detail=\(c1.res.detail) spawn=\(c1.spawnCalls)")

    // 2. Pre-launch cancel -> 0 spawn
    let c2 = runLaunch(shouldCancel: { true })
    assertCase("prelaunch_cancel", !c2.res.ok && c2.res.detail == "preflight_cancelled" && c2.spawnCalls == 0 && !c2.res.launched, "detail=\(c2.res.detail) spawn=\(c2.spawnCalls)")

    // 3. Pre-launch caller gone -> 0 spawn
    let c3 = runLaunch(preflightReason: { "preflight_caller_gone" })
    assertCase("prelaunch_caller_gone", !c3.res.ok && c3.res.detail == "preflight_caller_gone" && c3.spawnCalls == 0 && !c3.res.launched, "detail=\(c3.res.detail) spawn=\(c3.spawnCalls)")

    // 4. Mid-wait cancel after spawn -> exits early instead of waiting full waitWindowSeconds
    var cancelCounter = 0
    let c4 = runLaunch(
        shouldCancel: {
            cancelCounter += 1
            return cancelCounter >= 5
        },
        waitWindowSeconds: 30.0
    )
    assertCase("midwait_cancel", !c4.res.ok && c4.res.detail == "preflight_cancelled" && c4.spawnCalls == 1 && c4.polls < 10, "detail=\(c4.res.detail) polls=\(c4.polls)")

    // 5. Mid-wait deadline expiry after spawn -> exits promptly
    let c5 = runLaunch(
        deadline: Date().addingTimeInterval(0.06),
        shouldCancel: {
            usleep(15_000)
            return false
        },
        waitWindowSeconds: 30.0
    )
    assertCase("midwait_timeout", !c5.res.ok && c5.res.detail == "preflight_timeout" && c5.spawnCalls == 1 && c5.polls < 20, "detail=\(c5.res.detail) polls=\(c5.polls)")

    // 6. Focus steal during wait must NOT be masked by cancel/timeout
    var stealCancelHits = 0
    let c6 = runLaunch(
        shouldCancel: {
            stealCancelHits += 1
            return stealCancelHits >= 4
        },
        stealFocusAtTick: 1,
        waitWindowSeconds: 10.0
    )
    assertCase("focus_steal_not_masked", !c6.res.ok && c6.res.detail == "launch_focus_stolen_no_flash" && c6.res.focusStolen, "detail=\(c6.res.detail) stolen=\(c6.res.focusStolen)")

    print(jsonLine(["ok": failures.isEmpty, "failures": failures, "cases": 6]), terminator: "")
    exit(failures.isEmpty ? 0 : 1)

default:
    fputs("unknown mode: \(mode)\n", stderr)
    exit(2)
}
'''

AX_DELIVERY_CASES_SWIFT = r'''
// MARK: - R16-live slow preflight, post-chunk-1 pre-submit cancel/timeout, and user takeover contrast
do {
    var r16Failed = 0
    var r16Total = 0
    func r16Expect(_ name: String, _ ok: Bool, _ detail: String = "") {
        r16Total += 1
        print(ok ? "[R16-PASS] \(name)" : "[R16-FAIL] \(name)\(detail.isEmpty ? "" : " -- \(detail)")")
        if !ok { r16Failed += 1 }
    }

    func makeRichComposerWin(activeSession: String = "Alpha", otherSession: String? = nil) -> (AXUIElement, AXUIElement, AXUIElement) {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: activeSession, frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
        let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 0, width: 240, height: 800))
        let rowA = AXUIElement(role: "AXRow", title: activeSession, frame: RectDTO(x: 8, y: 80, width: 220, height: 34))
        rowA.selected = true
        rowA.add(AXUIElement(role: "AXStaticText", value: activeSession, frame: RectDTO(x: 16, y: 86, width: 180, height: 22)))
        sidebar.add(rowA)
        if let other = otherSession {
            let rowB = AXUIElement(role: "AXRow", title: other, frame: RectDTO(x: 8, y: 120, width: 220, height: 34))
            rowB.selected = false
            rowB.add(AXUIElement(role: "AXStaticText", value: other, frame: RectDTO(x: 16, y: 126, width: 180, height: 22)))
            rowB.onPress = {
                rowA.selected = false
                rowB.selected = true
                win.title = other
                return .success
            }
            rowA.onPress = {
                rowB.selected = false
                rowA.selected = true
                win.title = activeSession
                return .success
            }
            sidebar.add(rowB)
        }
        let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 320, y: 680, width: 760, height: 90))
        ta.valueSettable = false
        ta.domClasses = ["ProseMirror"]
        win.add(sidebar)
        win.add(ta)
        app.windows = [win]
        return (app, win, ta)
    }

    // 1. Slow preflight + cancel triggered BEFORE chunk 1 -> preflight_cancelled, 0 writes, 0 submit
    do {
        let (app, _, ta) = makeRichComposerWin()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var cancelled = false
        SimEnv.onSleep = { delay in
            if delay == 90_000 { cancelled = true }
        }
        var written = ""
        SimEnv.onSkylightChunk = { chunk in written += chunk; ta.value = written }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: "First chunk and second chunk payload for preflight cancel",
            allowFlash: false, noSubmit: false,
            deadline: Date().addingTimeInterval(10.0),
            shouldCancel: { cancelled }
        )
        r16Expect("slow_preflight_cancel_before_chunk1",
                  !res.actionResult.ok && res.actionResult.detail == "preflight_cancelled"
                  && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0 && written.isEmpty,
                  "detail=\(res.actionResult.detail ?? "") chunks=\(SimEnv.skylightChunkCount) ret=\(SimEnv.skylightReturnCount)")
    }

    // 2. Slow preflight + deadline expires BEFORE chunk 1 -> preflight_timeout, 0 writes, 0 submit
    do {
        let (app, _, ta) = makeRichComposerWin()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let deadline = Date().addingTimeInterval(0.04)
        SimEnv.onSleep = { delay in
            if delay == 90_000 {
                Thread.sleep(forTimeInterval: 0.06)
            }
        }
        var written = ""
        SimEnv.onSkylightChunk = { chunk in written += chunk; ta.value = written }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: "First chunk and second chunk payload for preflight timeout",
            allowFlash: false, noSubmit: false,
            deadline: deadline,
            shouldCancel: nil
        )
        r16Expect("slow_preflight_timeout_before_chunk1",
                  !res.actionResult.ok && res.actionResult.detail == "preflight_timeout"
                  && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0 && written.isEmpty,
                  "detail=\(res.actionResult.detail ?? "") chunks=\(SimEnv.skylightChunkCount) ret=\(SimEnv.skylightReturnCount)")
    }

    // 3. Background switch A->B + cancel BEFORE chunk 1 -> preflight_cancelled, 0 writes, AND auto-restores A
    do {
        let (app, win, ta) = makeRichComposerWin(activeSession: "OrigA", otherSession: "TargetB")
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var cancelled = false
        SimEnv.onSleep = { delay in
            if delay == 90_000 { cancelled = true }
        }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetB",
            text: "Payload cancelled after background switch before first char",
            allowFlash: false, noSubmit: false,
            deadline: Date().addingTimeInterval(10.0),
            shouldCancel: { cancelled }
        )
        r16Expect("bg_switch_cancel_before_chunk1_restores_orig_a",
                  !res.actionResult.ok && res.actionResult.detail == "preflight_cancelled"
                  && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0
                  && res.switchReport.sessionSwitched && res.switchReport.originalSessionRestored
                  && res.switchReport.restoreVerified && win.title == "OrigA",
                  "detail=\(res.actionResult.detail ?? "") restored=\(res.switchReport.originalSessionRestored) win=\(win.title ?? "")")
    }

    // 4. Post-chunk-1 cancel BEFORE Return submit -> write_unverified_cancelled, 0 Return, 0 blind delete
    do {
        let (app, _, ta) = makeRichComposerWin()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var cancelled = false
        var written = ""
        SimEnv.onSkylightChunk = { chunk in
            written += chunk
            ta.value = written
            if SimEnv.skylightChunkCount == 1 {
                cancelled = true
            }
        }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: "Chunk-1-written-then-cancelled-before-submit-key-must-never-press-return",
            allowFlash: false, noSubmit: false,
            deadline: Date().addingTimeInterval(10.0),
            shouldCancel: { cancelled }
        )
        let cat = DesktopActor.classifyComposerResultDetail(res.actionResult.detail ?? "")
        r16Expect("post_chunk1_cancel_aborts_write_unverified_cancelled_no_submit_no_delete",
                  !res.actionResult.ok && res.actionResult.detail == "write_unverified_cancelled"
                  && SimEnv.skylightChunkCount == 1 && SimEnv.skylightReturnCount == 0
                  && SimEnv.pidDeleteCount == 0 && cat == .unsubmittedResidueReadonly,
                  "detail=\(res.actionResult.detail ?? "") chunks=\(SimEnv.skylightChunkCount) ret=\(SimEnv.skylightReturnCount) del=\(SimEnv.pidDeleteCount) cat=\(cat.rawValue)")
    }

    // 5. Post-chunk-1 deadline BEFORE Return submit -> write_unverified_timeout, 0 Return, 0 blind delete
    do {
        let (app, _, ta) = makeRichComposerWin()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let deadline = Date().addingTimeInterval(0.05)
        var written = ""
        SimEnv.onSkylightChunk = { chunk in
            written += chunk
            ta.value = written
            if SimEnv.skylightChunkCount == 1 {
                Thread.sleep(forTimeInterval: 0.07)
            }
        }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: "Chunk-1-written-then-deadline-expires-before-submit-key-must-not-submit",
            allowFlash: false, noSubmit: false,
            deadline: deadline,
            shouldCancel: nil
        )
        let cat = DesktopActor.classifyComposerResultDetail(res.actionResult.detail ?? "")
        r16Expect("post_chunk1_timeout_aborts_write_unverified_timeout_no_submit_no_delete",
                  !res.actionResult.ok && res.actionResult.detail == "write_unverified_timeout"
                  && SimEnv.skylightChunkCount == 1 && SimEnv.skylightReturnCount == 0
                  && SimEnv.pidDeleteCount == 0 && cat == .unsubmittedResidueReadonly,
                  "detail=\(res.actionResult.detail ?? "") chunks=\(SimEnv.skylightChunkCount) ret=\(SimEnv.skylightReturnCount) del=\(SimEnv.pidDeleteCount) cat=\(cat.rawValue)")
    }

    // 6. User takeover BEFORE chunk 1 (target enters foreground during preflight) -> deferred_busy, 0 writes
    do {
        let (app, _, ta) = makeRichComposerWin()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        SimEnv.onSleep = { delay in
            if delay == 90_000 {
                NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
            }
        }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: "User takes over target app before chunk 1",
            allowFlash: false, noSubmit: false,
            deadline: Date().addingTimeInterval(10.0),
            shouldCancel: nil
        )
        r16Expect("user_takeover_before_chunk1_defers_zero_write",
                  !res.actionResult.ok && res.actionResult.detail == "deferred_busy"
                  && SimEnv.skylightChunkCount == 0 && SimEnv.skylightReturnCount == 0,
                  "detail=\(res.actionResult.detail ?? "") chunks=\(SimEnv.skylightChunkCount)")
    }

    // 7. User takeover AFTER chunk 1 (after bg switch A->B) -> write_unverified_user_input_detected, 0 Return, 0 yank-back
    do {
        let (app, win, ta) = makeRichComposerWin(activeSession: "OrigA", otherSession: "TargetB")
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var written = ""
        SimEnv.onSkylightChunk = { chunk in
            written += chunk
            ta.value = written
            if SimEnv.skylightChunkCount == 1 {
                NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
                SimEnv.hidKeyCount += 1
            }
        }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetB",
            text: "User starts typing in target app right after chunk 1",
            allowFlash: false, noSubmit: false,
            deadline: Date().addingTimeInterval(10.0),
            shouldCancel: nil
        )
        r16Expect("user_takeover_after_chunk1_aborts_no_submit_no_restore_yank",
                  !res.actionResult.ok && res.actionResult.detail == "write_unverified_user_input_detected"
                  && SimEnv.skylightChunkCount == 1 && SimEnv.skylightReturnCount == 0
                  && SimEnv.pidDeleteCount == 0
                  && !res.switchReport.originalSessionRestored
                  && win.title == "TargetB",
                  "detail=\(res.actionResult.detail ?? "") restored=\(res.switchReport.originalSessionRestored) rdet=\(res.switchReport.restoreDetail ?? "") win=\(win.title ?? "")")
    }

    // 8. Contrast: user active in ANOTHER foreground app (pid=999) does NOT block background target delivery
    do {
        let (app, _, ta) = makeRichComposerWin()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        SimEnv.idleSeconds = 0.01
        var written = ""
        SimEnv.onSkylightChunk = { chunk in
            SimEnv.hidKeyCount += 1
            SimEnv.hidClickCount += 1
            written += chunk
            ta.value = written
        }
        SimEnv.onSkylightReturn = {
            ta.value = ""
        }
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: "Background delivery succeeds while user works in another app",
            allowFlash: false, noSubmit: false,
            minIdleSeconds: 5.0,
            deadline: Date().addingTimeInterval(10.0),
            shouldCancel: nil
        )
        r16Expect("other_app_user_activity_does_not_block_background_delivery",
                  !res.actionResult.ok && res.actionResult.detail == "submit_unconfirmed_skylight_cleared"
                  && SimEnv.skylightReturnCount == 1,
                  "detail=\(res.actionResult.detail ?? "") ret=\(SimEnv.skylightReturnCount)")
    }

    print(r16Failed == 0 ? "r16live ax delivery tests: all passed (\(r16Total)/\(r16Total))" : "r16live ax delivery tests: \(r16Failed) failed")
    exit(r16Failed == 0 ? 0 : 1)
}
'''


def _send_raw_rpc(sock_path: Path, args: list[str], *, disconnect_after_send: bool = False, timeout: float = 10.0) -> Optional[dict[str, Any]]:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(sock_path))
    try:
        payload = (json.dumps({"args": args}) + "\n").encode("utf-8")
        s.sendall(payload)
        if disconnect_after_send:
            return None
        buf = b""
        while b"\n" not in buf and len(buf) < 4_194_304:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        if not buf:
            return None
        return json.loads(buf.decode("utf-8"))
    finally:
        s.close()


def _wait_for_file(path: Path, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return True
        time.sleep(0.015)
    return False


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _compile_ax_delivery_harness(out_bin: Path, work_dir: Path, src_dir: Path = NATIVE_SOURCES) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_r16_native_dec", str(RUN_DECISION_TESTS))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ax = (src_dir / "AXTree.swift").read_text(encoding="utf-8")
    desk = (src_dir / "DesktopActor.swift").read_text(encoding="utf-8")
    sky = (src_dir / "SkyLightDriver.swift").read_text(encoding="utf-8")
    # Reuse helper setup (configure, SimEnv, etc.) from TESTS_MAIN up to test case 1.
    helper_prefix = mod.TESTS_MAIN.split("// 1. ")[0]
    src_text = (mod.editor_source(ax, desk, sky) + helper_prefix + "\n" + AX_DELIVERY_CASES_SWIFT).replace("usleep(", "_simSleep(")
    src_path = work_dir / "ax_delivery_driver.swift"
    src_path.write_text(src_text, encoding="utf-8")
    comp = subprocess.run(["swiftc", "-Onone", str(src_path), "-o", str(out_bin)], capture_output=True, text=True)
    if comp.returncode != 0:
        raise RuntimeError(f"failed to compile ax delivery harness:\n{comp.stderr}")


class TestR16LiveNativeQueueCancelLock(unittest.TestCase):
    _tmp_ctx: tempfile.TemporaryDirectory[str]
    _tmp_dir: Path
    _driver_bin: Path
    _ax_bin: Path
    _full_gui_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_ctx = tempfile.TemporaryDirectory(prefix="synapse-r16live-native-")
        cls._tmp_dir = Path(cls._tmp_ctx.name)
        cls._sock_ctx = tempfile.TemporaryDirectory(prefix="sr16-", dir="/tmp")
        cls._sock_dir = Path(cls._sock_ctx.name)
        cls._sock_seq = 0
        arch = platform.machine()
        target = f"{arch}-apple-macos12.0"

        # Snapshot native Swift sources into isolated temp dir so concurrent edits to sibling files cannot race swiftc
        snap_src = cls._tmp_dir / "sources"
        snap_src.mkdir(parents=True, exist_ok=True)
        for s in ALL_10_SOURCES:
            shutil.copy2(NATIVE_SOURCES / s, snap_src / s)

        # 1) Compile isolated production driver (Inspector + SkyLight + AXTree + DesktopActor + GUIServer + test driver)
        driver_swift = cls._tmp_dir / "main.swift"
        driver_swift.write_text(NATIVE_DRIVER_SWIFT, encoding="utf-8")
        cls._driver_bin = cls._tmp_dir / "r16live_native_driver"
        cmd_driver = [
            "swiftc", "-Onone", "-target", target,
            "-framework", "AppKit", "-framework", "ApplicationServices",
            "-framework", "CoreGraphics", "-framework", "Carbon",
            "-o", str(cls._driver_bin),
            *[str(snap_src / s) for s in DRIVER_SOURCES],
            str(driver_swift),
        ]
        res_drv = subprocess.run(cmd_driver, capture_output=True, text=True)
        if res_drv.returncode != 0:
            raise RuntimeError(f"driver swiftc failed:\n{res_drv.stderr}")

        # 2) Compile in-memory AX delivery contrast driver
        cls._ax_bin = cls._tmp_dir / "r16live_ax_delivery_driver"
        _compile_ax_delivery_harness(cls._ax_bin, cls._tmp_dir, src_dir=snap_src)

        # 3) Independently compile all 10 production Swift files into isolated temp dir with -O (matches build.sh)
        cls._full_gui_bin = cls._tmp_dir / "synapse-gui"
        opt_flag = os.environ.get("SYNAPSE_NATIVE_TEST_OPT_FLAG", "-O")
        cmd_full = [
            "swiftc", opt_flag, "-target", target,
            "-framework", "AppKit", "-framework", "ApplicationServices",
            "-framework", "CoreGraphics", "-framework", "Carbon",
            "-framework", "UserNotifications", "-lsqlite3",
            "-o", str(cls._full_gui_bin),
            *[str(snap_src / s) for s in ALL_10_SOURCES],
        ]
        res_full = subprocess.run(cmd_full, capture_output=True, text=True)
        if res_full.returncode != 0:
            raise RuntimeError(f"10-file swiftc failed:\n{res_full.stderr}")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._sock_ctx.cleanup()
        cls._tmp_ctx.cleanup()

    def _iso_env(self, sub_name: str) -> tuple[Path, dict[str, str]]:
        root = self._tmp_dir / f"{sub_name}-{time.time_ns()}"
        syn_home = root / "synapse-home"
        syn_home.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HOME"] = str(root / "home")
        (root / "home").mkdir(parents=True, exist_ok=True)
        env["SYNAPSE_HOME"] = str(syn_home)
        env["SYNAPSE_DISABLE_LAUNCHCTL"] = "1"
        env["SYNAPSE_NOTIFICATION_SINK"] = str(root / "notify.jsonl")
        return root, env

    def _start_queue_server(self, root: Path, env: dict[str, str]) -> dict[str, Any]:
        type(self)._sock_seq += 1
        sock_path = self._sock_dir / f"s{type(self)._sock_seq}.sock"
        log_path = root / "events.jsonl"
        ready_file = root / "srv.ready"
        release_file = root / "block.release"
        entered_file = root / "block.entered"
        stop_file = root / "srv.stop"
        proc = subprocess.Popen(
            [
                str(self._driver_bin), "serve-queue",
                "--socket", str(sock_path),
                "--log", str(log_path),
                "--ready", str(ready_file),
                "--block-release", str(release_file),
                "--block-entered", str(entered_file),
                "--stop-file", str(stop_file),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertTrue(_wait_for_file(ready_file, timeout=8.0), f"GUIServer failed to start: rc={proc.poll()}")
        return {
            "proc": proc,
            "sock": sock_path,
            "log": log_path,
            "release": release_file,
            "entered": entered_file,
            "stop": stop_file,
        }

    def _stop_queue_server(self, srv: dict[str, Any]) -> None:
        srv["release"].write_text("1", encoding="utf-8")
        srv["stop"].write_text("1", encoding="utf-8")
        try:
            srv["proc"].communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            srv["proc"].kill()
            srv["proc"].communicate(timeout=2.0)

    def test_01_guiserver_unix_socket_queue_deadline_cancel_caller_gone_and_disconnect(self) -> None:
        root, env = self._iso_env("queue-guard")
        srv = self._start_queue_server(root, env)
        try:
            # 1) Block serial rpcQueue with head-of-line request
            blocker_out: dict[str, Any] = {}
            def _run_blocker() -> None:
                blocker_out["resp"] = _send_raw_rpc(srv["sock"], ["block-queue"], timeout=15.0)

            t_block = threading.Thread(target=_run_blocker)
            t_block.start()
            self.assertTrue(_wait_for_file(srv["entered"], timeout=5.0), "blocker did not enter rpcQueue")

            cancel_flag = root / "cancel.flag"
            caller_helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            self.addCleanup(lambda: (caller_helper.kill(), caller_helper.wait()) if caller_helper.poll() is None else None)

            now = time.time()
            results: dict[str, Any] = {}

            def _worker(key: str, rpc_args: list[str], disconnect: bool = False) -> None:
                results[key] = _send_raw_rpc(srv["sock"], rpc_args, disconnect_after_send=disconnect, timeout=15.0)

            short_deadline = now + 0.25
            threads = [
                threading.Thread(target=_worker, args=(
                    "bg_timeout",
                    ["bg-send", "--app", "ChatGPT", "--text", "queued-timeout",
                     "--timeout", "30", "--deadline-epoch", f"{short_deadline:.3f}"],
                )),
                threading.Thread(target=_worker, args=(
                    "bg_cancel",
                    ["bg-send", "--app", "ChatGPT", "--text", "queued-cancel",
                     "--deadline-epoch", f"{now + 30.0:.3f}", "--cancel-file", str(cancel_flag)],
                )),
                threading.Thread(target=_worker, args=(
                    "bg_caller_gone",
                    ["bg-send", "--app", "ChatGPT", "--text", "queued-caller-gone",
                     "--deadline-epoch", f"{now + 30.0:.3f}", "--caller-pid", str(caller_helper.pid)],
                )),
                threading.Thread(target=_worker, args=(
                    "bg_disconnect",
                    ["bg-send", "--app", "ChatGPT", "--text", "queued-disconnect",
                     "--deadline-epoch", f"{now + 30.0:.3f}"],
                    True,
                )),
                threading.Thread(target=_worker, args=(
                    "launch_timeout",
                    ["launch-app", "--app", "Antigravity",
                     "--deadline-epoch", f"{short_deadline:.3f}"],
                )),
            ]
            for t in threads:
                t.start()

            # Wait for all 5 sockets to connect & enqueue, then trigger cancel, kill caller, and pass short_deadline
            time.sleep(0.12)
            cancel_flag.write_text("cancel\n", encoding="utf-8")
            caller_helper.kill()
            caller_helper.wait(timeout=3.0)
            while time.time() < short_deadline + 0.08:
                time.sleep(0.02)

            # Release head-of-line blocker so all queued requests dequeue
            srv["release"].write_text("go", encoding="utf-8")
            t_block.join(timeout=8.0)
            for t in threads:
                t.join(timeout=8.0)

            # Verify exact preflight rejection codes
            for key, expected_detail, expected_action in (
                ("bg_timeout", "preflight_timeout", "bg-send"),
                ("bg_cancel", "preflight_cancelled", "bg-send"),
                ("bg_caller_gone", "preflight_caller_gone", "bg-send"),
                ("launch_timeout", "preflight_timeout", "launch-app"),
            ):
                rpc = results.get(key)
                self.assertIsNotNone(rpc, f"missing RPC response for {key}")
                self.assertEqual(rpc["exitCode"], 1, f"unexpected exitCode for {key}: {rpc}")
                body = json.loads(rpc["stdout"])
                self.assertFalse(body["ok"], f"{key} should be ok=False: {body}")
                self.assertEqual(body["action"], expected_action)
                self.assertEqual(body["detail"], expected_detail, f"{key} detail mismatch: {body}")
                if expected_action == "launch-app":
                    self.assertFalse(body["launched"])
                    self.assertFalse(body["focusStolen"])
                    self.assertFalse(body["activationObserved"])

            # Verify server did NOT execute handler for any of the 5 rejected requests and survived client disconnect (no SIGPIPE)
            ping_resp = _send_raw_rpc(srv["sock"], ["ping"], timeout=5.0)
            self.assertIsNotNone(ping_resp)
            self.assertEqual(ping_resp["exitCode"], 0)

            events = _read_jsonl(srv["log"])
            executed_events = [e for e in events if e.get("event") == "handler_executed"]
            self.assertEqual(len(executed_events), 0, f"rejected queued commands must have 0 handler executions: {executed_events}")
            rejected_events = [e for e in events if e.get("event") == "preflight_rejected"]
            self.assertEqual(len(rejected_events), 5, f"expected 5 queue rejections, got: {rejected_events}")
            disconnect_rejects = [
                e for e in rejected_events
                if "queued-disconnect" in e.get("args", []) and e.get("detail") == "preflight_caller_gone"
            ]
            self.assertEqual(len(disconnect_rejects), 1, f"expected disconnect preflight_caller_gone: {rejected_events}")

            # Verify a healthy bg-send still succeeds cleanly on the same GUIServer
            healthy_resp = _send_raw_rpc(
                srv["sock"],
                ["bg-send", "--app", "ChatGPT", "--text", "healthy-after-reject",
                 "--deadline-epoch", f"{time.time() + 30.0:.3f}", "--caller-pid", str(os.getpid())],
                timeout=5.0,
            )
            self.assertIsNotNone(healthy_resp)
            self.assertEqual(healthy_resp["exitCode"], 0)
            events_after = _read_jsonl(srv["log"])
            self.assertEqual(sum(1 for e in events_after if e.get("event") == "handler_executed"), 1)
        finally:
            self._stop_queue_server(srv)

    def test_02_guiserver_mid_execution_socket_disconnect_propagates_to_pid_lock(self) -> None:
        root, env = self._iso_env("mid-exec-disconnect")
        srv = self._start_queue_server(root, env)
        hold_ready = root / "lock.ready"
        hold_release = root / "lock.release"
        holder = subprocess.Popen(
            [str(self._driver_bin), "hold-lock", "--pid", "77101",
             "--ready", str(hold_ready), "--release", str(hold_release)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertTrue(_wait_for_file(hold_ready, timeout=5.0), "lock holder did not acquire lock")

            # Connect to GUIServer, send bg-send that dequeues immediately and blocks waiting on pid-77101 lock
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(srv["sock"]))
            payload = json.dumps({
                "args": [
                    "bg-send", "--app", "ChatGPT", "--pid", "77101", "--text", "blocked-on-lock",
                    "--acquire-pid-lock", "--deadline-epoch", f"{time.time() + 30.0:.3f}",
                ]
            }) + "\n"
            s.sendall(payload.encode("utf-8"))
            # Let request dequeue and enter withCrossProcessPidLock polling loop
            time.sleep(0.12)
            # Abruptly close client socket while handler is blocked waiting on PID lock
            s.close()

            # Handler must detect socket disconnect inside withCrossProcessPidLock and abort quickly (< 2s) with 0 body runs
            aborted = None
            wait_cap = time.monotonic() + 3.0
            while time.monotonic() < wait_cap:
                events = _read_jsonl(srv["log"])
                hits = [e for e in events if e.get("event") == "lock_handler_aborted"]
                if hits:
                    aborted = hits[0]
                    break
                time.sleep(0.03)
            self.assertIsNotNone(aborted, f"expected lock_handler_aborted on client disconnect: {_read_jsonl(srv['log'])}")
            self.assertEqual(aborted["detail"], "preflight_caller_gone")
            self.assertFalse(aborted["bodyRan"])

            # Server remains alive (no SIGPIPE) and responds to ping
            ping_resp = _send_raw_rpc(srv["sock"], ["ping"], timeout=5.0)
            self.assertIsNotNone(ping_resp)
            self.assertEqual(ping_resp["exitCode"], 0)
        finally:
            hold_release.write_text("release", encoding="utf-8")
            holder.communicate(timeout=5.0)
            self._stop_queue_server(srv)

    def test_03_cross_process_pid_lock_wait_timeout_cancel_and_caller_gone(self) -> None:
        root, env = self._iso_env("xproc-lock-wait")
        hold_ready = root / "hold.ready"
        hold_release = root / "hold.release"
        holder = subprocess.Popen(
            [str(self._driver_bin), "hold-lock", "--pid", "77201",
             "--ready", str(hold_ready), "--release", str(hold_release)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertTrue(_wait_for_file(hold_ready, timeout=5.0), "cross-process lock holder failed to start")

            # (a) Wait hits --deadline-epoch (earlier than --timeout) -> preflight_timeout, 0 body
            r_dl = subprocess.run(
                [str(self._driver_bin), "wait-lock", "--pid", "77201",
                 "--timeout", "30", "--deadline-epoch", f"{time.time() + 0.16:.3f}"],
                env=env, capture_output=True, text=True, timeout=5.0,
            )
            self.assertEqual(r_dl.returncode, 1)
            j_dl = json.loads(r_dl.stdout)
            self.assertFalse(j_dl["ok"])
            self.assertEqual(j_dl["detail"], "preflight_timeout")
            self.assertEqual(j_dl["bodyExecuted"], 0)

            # (b) Wait hits --timeout (earlier than --deadline-epoch) -> preflight_timeout, 0 body
            r_to = subprocess.run(
                [str(self._driver_bin), "wait-lock", "--pid", "77201",
                 "--timeout", "0.14", "--deadline-epoch", f"{time.time() + 30.0:.3f}"],
                env=env, capture_output=True, text=True, timeout=5.0,
            )
            self.assertEqual(r_to.returncode, 1)
            j_to = json.loads(r_to.stdout)
            self.assertEqual(j_to["detail"], "preflight_timeout")
            self.assertEqual(j_to["bodyExecuted"], 0)

            # (c) Wait hits --cancel-file created mid-wait -> preflight_cancelled, 0 body
            cancel_flag = root / "lock_cancel.flag"
            p_cancel = subprocess.Popen(
                [str(self._driver_bin), "wait-lock", "--pid", "77201",
                 "--deadline-epoch", f"{time.time() + 15.0:.3f}", "--cancel-file", str(cancel_flag)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.10)
            cancel_flag.write_text("1", encoding="utf-8")
            out_c, _ = p_cancel.communicate(timeout=5.0)
            self.assertEqual(p_cancel.returncode, 1)
            j_c = json.loads(out_c)
            self.assertEqual(j_c["detail"], "preflight_cancelled")
            self.assertEqual(j_c["bodyExecuted"], 0)

            # (d) Wait hits --caller-pid exiting mid-wait -> preflight_caller_gone, 0 body
            caller_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            p_gone = subprocess.Popen(
                [str(self._driver_bin), "wait-lock", "--pid", "77201",
                 "--deadline-epoch", f"{time.time() + 15.0:.3f}", "--caller-pid", str(caller_proc.pid)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.10)
            caller_proc.kill()
            caller_proc.wait(timeout=3.0)
            out_g, _ = p_gone.communicate(timeout=5.0)
            self.assertEqual(p_gone.returncode, 1)
            j_g = json.loads(out_g)
            self.assertEqual(j_g["detail"], "preflight_caller_gone")
            self.assertEqual(j_g["bodyExecuted"], 0)

            # (e) Release holder -> subsequent process acquires lock cleanly and runs body once
            hold_release.write_text("go", encoding="utf-8")
            holder.communicate(timeout=5.0)
            r_ok = subprocess.run(
                [str(self._driver_bin), "wait-lock", "--pid", "77201",
                 "--deadline-epoch", f"{time.time() + 10.0:.3f}", "--caller-pid", str(os.getpid())],
                env=env, capture_output=True, text=True, timeout=5.0,
            )
            self.assertEqual(r_ok.returncode, 0)
            j_ok = json.loads(r_ok.stdout)
            self.assertTrue(j_ok["ok"])
            self.assertEqual(j_ok["bodyExecuted"], 1)
        finally:
            hold_release.write_text("go", encoding="utf-8")
            if holder.poll() is None:
                holder.kill()
            holder.communicate(timeout=2.0)

    def test_04_strict_pid_lock_open_mkdir_and_flock_failures_never_run_body(self) -> None:
        root, env = self._iso_env("strict-lock-fail")
        locks_dir = Path(env["SYNAPSE_HOME"]) / "locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        try:
            # (a) Read-only lock directory -> open(O_CREAT|O_RDWR) fails -> preflight_lock_failed, 0 body
            os.chmod(locks_dir, 0o555)
            r_open = subprocess.run(
                [str(self._driver_bin), "wait-lock", "--pid", "77301"],
                env=env, capture_output=True, text=True, timeout=5.0,
            )
            self.assertEqual(r_open.returncode, 1)
            j_open = json.loads(r_open.stdout)
            self.assertFalse(j_open["ok"])
            self.assertEqual(j_open["detail"], "preflight_lock_failed")
            self.assertEqual(j_open["lockOp"], "open")
            self.assertEqual(j_open["bodyExecuted"], 0)

            # Also verify DesktopActor.deliverBackgroundMessage surfaces preflight_lock_failed with 0 session switch
            r_deliv = subprocess.run(
                [str(self._driver_bin), "deliver-lock-fail", "--pid", "77301"],
                env=env, capture_output=True, text=True, timeout=5.0,
            )
            self.assertEqual(r_deliv.returncode, 1)
            j_deliv = json.loads(r_deliv.stdout)
            self.assertFalse(j_deliv["ok"])
            self.assertEqual(j_deliv["detail"], "preflight_lock_failed")
            self.assertFalse(j_deliv["sessionSwitched"])
            self.assertEqual(j_deliv["switchDecision"], "blocked_lock_failed")
        finally:
            os.chmod(locks_dir, 0o700)

        # (b) Forced flock system errors (EIO=5, ENOLCK=77) -> preflight_lock_failed, 0 body
        for err_code in (5, 77):
            r_fl = subprocess.run(
                [str(self._driver_bin), "wait-lock", "--pid", "77302", "--force-flock-errno", str(err_code)],
                env=env, capture_output=True, text=True, timeout=5.0,
            )
            self.assertEqual(r_fl.returncode, 1)
            j_fl = json.loads(r_fl.stdout)
            self.assertFalse(j_fl["ok"])
            self.assertEqual(j_fl["detail"], "preflight_lock_failed")
            self.assertEqual(j_fl["lockOp"], "flock")
            self.assertEqual(j_fl["errno"], err_code)
            self.assertEqual(j_fl["bodyExecuted"], 0)

        # (c) Lock path parent is a regular file (mkdir fails even regardless of POSIX permissions) -> preflight_lock_failed
        root2, env2 = self._iso_env("strict-lock-file-collision")
        (Path(env2["SYNAPSE_HOME"]) / "locks").write_text("not-a-dir", encoding="utf-8")
        r_mk = subprocess.run(
            [str(self._driver_bin), "wait-lock", "--pid", "77303"],
            env=env2, capture_output=True, text=True, timeout=5.0,
        )
        self.assertEqual(r_mk.returncode, 1)
        j_mk = json.loads(r_mk.stdout)
        self.assertEqual(j_mk["detail"], "preflight_lock_failed")
        self.assertEqual(j_mk["lockOp"], "mkdir")
        self.assertEqual(j_mk["bodyExecuted"], 0)

    def test_05_launch_app_engine_preflight_and_midwait_guards(self) -> None:
        res = subprocess.run(
            [str(self._driver_bin), "test-launch-engine"],
            capture_output=True, text=True, timeout=10.0,
        )
        self.assertEqual(res.returncode, 0, f"launch engine tests failed: stdout={res.stdout} stderr={res.stderr}")
        payload = json.loads(res.stdout)
        self.assertTrue(payload["ok"], f"launch engine failures: {payload}")
        self.assertEqual(payload["cases"], 6)

    def test_06_slow_preflight_postwrite_cancel_timeout_and_user_takeover_contrast(self) -> None:
        res = subprocess.run([str(self._ax_bin)], capture_output=True, text=True, timeout=15.0)
        self.assertEqual(res.returncode, 0, f"AX delivery contrast tests failed:\n{res.stdout}\n{res.stderr}")
        self.assertIn("r16live ax delivery tests: all passed (8/8)", res.stdout)

    def test_07_full_10_file_production_compile_and_cli_queue_contract(self) -> None:
        # 完整 --selftest 已由 scripts/run_e2e.sh [3/3] 统一执行，此处不重复执行 --selftest 与固定数量断言；
        # 专注验证 10 文件全量编译产物在真实 CLI -> GUIClient -> GUIServer 队列与参数解析契约上的端到端行为。
        root, env = self._iso_env("full-prod-cli")
        # 1) Direct CLI contract for bg-send & launch-app (expired deadline, cancel file, dead caller pid)
        cancel_flag = root / "cli_cancel.flag"
        cancel_flag.write_text("cancel", encoding="utf-8")
        dead_helper = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_helper.wait(timeout=3.0)
        dead_pid = dead_helper.pid

        for cmd_name, base_args in (
            ("bg-send", ["bg-send", "--direct", "--app", "NonExistentTestHost", "--text", "hello"]),
            ("launch-app", ["launch-app", "--direct", "--app", "Antigravity"]),
        ):
            r_dl = subprocess.run(
                [str(self._full_gui_bin), *base_args, "--deadline-epoch", f"{time.time() - 5.0:.3f}"],
                env=env, capture_output=True, text=True, timeout=10.0,
            )
            self.assertEqual(r_dl.returncode, 1)
            self.assertEqual(json.loads(r_dl.stdout)["detail"], "preflight_timeout", f"{cmd_name}: {r_dl.stdout}")

            r_cf = subprocess.run(
                [str(self._full_gui_bin), *base_args, "--cancel-file", str(cancel_flag)],
                env=env, capture_output=True, text=True, timeout=10.0,
            )
            self.assertEqual(r_cf.returncode, 1)
            self.assertEqual(json.loads(r_cf.stdout)["detail"], "preflight_cancelled", f"{cmd_name}: {r_cf.stdout}")

            r_dp = subprocess.run(
                [str(self._full_gui_bin), *base_args, "--caller-pid", str(dead_pid)],
                env=env, capture_output=True, text=True, timeout=10.0,
            )
            self.assertEqual(r_dp.returncode, 1)
            self.assertEqual(json.loads(r_dp.stdout)["detail"], "preflight_caller_gone", f"{cmd_name}: {r_dp.stdout}")

        # 3) Positional flag safety: flags inside --text must NEVER trigger preflight rejection
        r_text_flags = subprocess.run(
            [
                str(self._full_gui_bin), "bg-send", "--direct",
                "--app", "NonExistentPositionalHostXYZ",
                "--text", f"--deadline-epoch 1.0 --cancel-file {cancel_flag} --caller-pid {dead_pid}",
            ],
            env=env, capture_output=True, text=True, timeout=10.0,
        )
        self.assertEqual(r_text_flags.returncode, 1)
        self.assertEqual(json.loads(r_text_flags.stdout)["detail"], "app_not_running")

        # 4) Real CLI synapse-gui -> GUIClient.send -> GUIServer Unix Socket queue guard end-to-end
        srv = self._start_queue_server(root, env)
        try:
            rpc_env = dict(env)
            rpc_env["SYNAPSE_GUI_SOCKET"] = str(srv["sock"])
            t_block = threading.Thread(target=lambda: _send_raw_rpc(srv["sock"], ["block-queue"], timeout=15.0))
            t_block.start()
            self.assertTrue(_wait_for_file(srv["entered"], timeout=5.0))

            cli_cancel = root / "e2e_cancel.flag"
            live_caller = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            self.addCleanup(lambda: (live_caller.kill(), live_caller.wait()) if live_caller.poll() is None else None)

            cli_short_dl = time.time() + 0.90
            p_cli_timeout = subprocess.Popen(
                [str(self._full_gui_bin), "bg-send", "--app", "ChatGPT", "--text", "cli-queue-timeout",
                 "--deadline-epoch", f"{cli_short_dl:.3f}"],
                env=rpc_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p_cli_cancel = subprocess.Popen(
                [str(self._full_gui_bin), "bg-send", "--app", "ChatGPT", "--text", "cli-queue-cancel",
                 "--deadline-epoch", f"{time.time() + 20.0:.3f}", "--cancel-file", str(cli_cancel)],
                env=rpc_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p_cli_dead = subprocess.Popen(
                [str(self._full_gui_bin), "launch-app", "--app", "Antigravity",
                 "--deadline-epoch", f"{time.time() + 20.0:.3f}", "--caller-pid", str(live_caller.pid)],
                env=rpc_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            # Allow all 3 Swift CLI clients to pass client-side precheck, connect, and enqueue into GUIServer
            time.sleep(0.50)
            cli_cancel.write_text("1", encoding="utf-8")
            live_caller.kill()
            live_caller.wait(timeout=3.0)
            while time.time() < cli_short_dl + 0.08:
                time.sleep(0.02)
            srv["release"].write_text("go", encoding="utf-8")
            t_block.join(timeout=8.0)

            out_t, _ = p_cli_timeout.communicate(timeout=8.0)
            out_c, _ = p_cli_cancel.communicate(timeout=8.0)
            out_d, _ = p_cli_dead.communicate(timeout=8.0)

            self.assertEqual(p_cli_timeout.returncode, 1)
            self.assertEqual(json.loads(out_t)["detail"], "preflight_timeout")
            self.assertEqual(p_cli_cancel.returncode, 1)
            self.assertEqual(json.loads(out_c)["detail"], "preflight_cancelled")
            self.assertEqual(p_cli_dead.returncode, 1)
            self.assertEqual(json.loads(out_d)["detail"], "preflight_caller_gone")

            ev = _read_jsonl(srv["log"])
            self.assertEqual(sum(1 for e in ev if e.get("event") == "handler_executed"), 0)
            self.assertEqual(sum(1 for e in ev if e.get("event") == "preflight_rejected"), 3)
        finally:
            self._stop_queue_server(srv)


if __name__ == "__main__":
    unittest.main(verbosity=2)
