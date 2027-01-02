// 独立真实 Electron 重挂回归夹具（由 tests/electron_readback/run.swift 编译并指向自己启动的隔离 Electron.app）
// 覆盖真实原会话差异：[42,0,16] 单 AXGroup 两 AXStaticText + 顶层 \n\n + 焦点短跳回 AXWebArea + 0,0 起始光标 + AXSelectedText=noValue/AXStringForRange + 防重放。
import AppKit
import Foundation

func require(_ cond: Bool, _ msg: String) throws {
    if !cond { throw NSError(domain: "ElectronRemount", code: 1, userInfo: [NSLocalizedDescriptionKey: msg]) }
}

func runRemount() throws {
    let args = CommandLine.arguments
    guard args.count >= 5, let pid = Int32(args[1]) else {
        throw NSError(domain: "ElectronRemount", code: 2, userInfo: [NSLocalizedDescriptionKey: "usage: remount_case <pid> <windowTitle> <claimDir> <rid>"])
    }
    let title = args[2]
    let claimDir = args[3]
    let rid = args[4]
    let fm = FileManager.default
    guard let target = NSRunningApplication(processIdentifier: pid) else {
        throw NSError(domain: "ElectronRemount", code: 3, userInfo: [NSLocalizedDescriptionKey: "target_pid_not_found"])
    }
    func checkBg() throws {
        try require(
            !target.isTerminated && !target.isActive && target.activationPolicy == .prohibited
                && NSWorkspace.shared.frontmostApplication?.processIdentifier != pid,
            "remount_target_not_isolated_background"
        )
    }
    try checkBg()
    for _ in 0..<40 {
        try checkBg()
        let d = AXTreeReader.checkDrafts(appName: "Electron", pid: pid, windowTitle: title)
        if d.ok && d.textAreasFound == 1 && !d.allEmpty { break }
        usleep(50_000)
    }

    let prefix = "[synapse:\(rid)]\n\n" + String(repeating: "字", count: 16)
    let h = AXTreeReader.sha256Hex(prefix)
    let fullH = AXTreeReader.sha256Hex(prefix + "尾")
    let convId = "conv-1234567890abcdef"
    let msgId = "msg-1234567890abcdef"

    let aborted: [String: Any] = [
        "version": 2,
        "state": "aborted_before_delete",
        "detail": "retract_aborted_focus_changed",
        "receiptId": rid,
        "conversationId": convId,
        "messageId": msgId,
        "expectedSha256": h,
        "claimToken": "TEST-FOCUS-ABORT-0",
        "deleted": false,
        "verifiedEmpty": false,
        "selectionVerified": false,
        "targetInBackground": true,
    ]
    let abortedData = try JSONSerialization.data(withJSONObject: aborted)
    let abortedPath = URL(fileURLWithPath: claimDir).appendingPathComponent("\(rid).json")
    try abortedData.write(to: abortedPath)
    try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: abortedPath.path)
    let focusAbortProof = AXTreeReader.sha256Hex(String(decoding: abortedData, as: UTF8.self))

    let cancelCheck: () -> Bool = {
        target.isTerminated || target.isActive || NSWorkspace.shared.frontmostApplication?.processIdentifier == pid
    }

    // 1) 未传 start-caret 二次授权时，0,0 光标必须严格拦截（零删除）
    let blockedNoStart = AXTreeReader.retractExactResidue(
        appName: "Electron", pid: pid, windowTitle: title, sessionTitle: title,
        receiptId: rid, conversationId: convId, messageId: msgId,
        expectedFullSha256: fullH, expectedSha256: h, expectedTextLen: 60,
        expectedTopSha256: h, expectedParagraphLengths: [42, 0, 16],
        claimDir: claimDir, claimToken: "SYNTH-NO-START",
        reauthorizedFocusAbort: focusAbortProof, reauthorizedStartCaret: false,
        dryRun: true, requireBackground: true, shouldCancel: cancelCheck
    )
    try checkBg()
    try require(!blockedNoStart.ok && blockedNoStart.detail == "retract_aborted_selection_changed" && blockedNoStart.observedSelectedRange == "0,0",
                "expected start-caret dry-run guard without auth, got \(blockedNoStart.detail) range=\(blockedNoStart.observedSelectedRange ?? "nil")")

    // 2) 携带 start-caret 授权的 dry-run 只读核验
    let dry = AXTreeReader.retractExactResidue(
        appName: "Electron", pid: pid, windowTitle: title, sessionTitle: title,
        receiptId: rid, conversationId: convId, messageId: msgId,
        expectedFullSha256: fullH, expectedSha256: h, expectedTextLen: 60,
        expectedTopSha256: h, expectedParagraphLengths: [42, 0, 16],
        claimDir: claimDir, claimToken: "SYNTH-REMOUNT-001",
        reauthorizedFocusAbort: focusAbortProof, reauthorizedStartCaret: true,
        dryRun: true, requireBackground: true, shouldCancel: cancelCheck
    )
    try checkBg()
    try require(dry.ok && dry.detail == "dry_run_retract_ready" && dry.observedParagraphLengths == [42, 0, 16] && dry.observedSelectedRange == "0,0",
                "dry_run failed: detail=\(dry.detail) paras=\(dry.observedParagraphLengths) range=\(dry.observedSelectedRange ?? "nil")")

    // 3) 真实一次性受权执行撤回（含首次焦点短跳回 AXWebArea 后重挂恢复 + AXStringForRange 核验 + 清空核实）
    let execRes = AXTreeReader.retractExactResidue(
        appName: "Electron", pid: pid, windowTitle: title, sessionTitle: title,
        receiptId: rid, conversationId: convId, messageId: msgId,
        expectedFullSha256: fullH, expectedSha256: h, expectedTextLen: 60,
        expectedTopSha256: h, expectedParagraphLengths: [42, 0, 16],
        claimDir: claimDir, claimToken: "SYNTH-REMOUNT-001",
        reauthorizedFocusAbort: focusAbortProof, reauthorizedStartCaret: true,
        dryRun: false, requireBackground: true, shouldCancel: cancelCheck
    )
    try checkBg()
    try require(execRes.ok && execRes.detail == "exact_residue_retracted_verified_empty" && execRes.deleted && execRes.verifiedEmpty && execRes.targetInBackground && !execRes.focusStolen,
                "exec failed: detail=\(execRes.detail) del=\(execRes.deleted) empty=\(execRes.verifiedEmpty)")

    // 4) 重放二次撤回必须阻断
    let replay = AXTreeReader.retractExactResidue(
        appName: "Electron", pid: pid, windowTitle: title, sessionTitle: title,
        receiptId: rid, conversationId: convId, messageId: msgId,
        expectedFullSha256: fullH, expectedSha256: h, expectedTextLen: 60,
        expectedTopSha256: h, expectedParagraphLengths: [42, 0, 16],
        claimDir: claimDir, claimToken: "SYNTH-REMOUNT-002",
        reauthorizedFocusAbort: focusAbortProof, reauthorizedStartCaret: true,
        dryRun: false, requireBackground: true, shouldCancel: cancelCheck
    )
    try checkBg()
    try require(!replay.ok && replay.detail == "preflight_retract_already_consumed", "replay not blocked: \(replay.detail)")

    let summary: [String: Any] = [
        "ok": true,
        "guardWithoutStartCaret": blockedNoStart.detail,
        "dryRun": dry.detail,
        "dryRunObservedParagraphs": dry.observedParagraphLengths,
        "dryRunObservedSelectedRange": dry.observedSelectedRange ?? "",
        "dryRunFocusedMatchesComposer": dry.focusedElementMatchesComposer ?? false,
        "execDetail": execRes.detail,
        "execVerifiedEmpty": execRes.verifiedEmpty,
        "execSelectionVerified": execRes.selectionVerified,
        "replayDetail": replay.detail,
    ]
    let out = try JSONSerialization.data(withJSONObject: summary, options: [.sortedKeys])
    print(String(decoding: out, as: UTF8.self))
}

do {
    try runRemount()
} catch {
    fputs("[FAIL] \(error.localizedDescription)\n", stderr)
    exit(1)
}
