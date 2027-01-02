import AppKit
import CryptoKit
import Foundation
import SQLite3

// MARK: - 统一命令执行器（本地直跑与 GUIServer 守护模式共用）

struct RuntimeInfoDTO: Codable {
    let ok: Bool
    let action: String
    let pid: Int32
    let startedAt: Int
    let executablePath: String
    let bundlePath: String?
    let loadedBinarySha256: String?
    let onDiskBinarySha256: String?
    let stale: Bool
    let capabilities: [String]
    let permissions: PermissionReport
}

enum CommandDispatcher {
    static let runtimeStartedAtEpoch: Int = Int(Date().timeIntervalSince1970)
    static let runtimeExecutablePath: String = {
        let raw = Bundle.main.executablePath ?? CommandLine.arguments.first ?? ""
        return URL(fileURLWithPath: raw).resolvingSymlinksInPath().path
    }()
    static let runtimeBundlePath: String? = {
        let p = Bundle.main.bundlePath
        return p.hasSuffix(".app") ? p : nil
    }()
    static let loadedBinarySha256: String? = sha256File(atPath: runtimeExecutablePath)
    static let runtimeCapabilities: [String] = [
        "runtime_info_v1",
        "readonly_queue_isolated",
        "sigpipe_ignored",
        "native_submit_proof_0600",
        "chromium_indent_readback",
        "start_caret_novalue_string_for_range",
        "dual_page_hidden_webarea_pruned",
        "retract_verified_residue_v2",
    ]

    static func sha256File(atPath path: String) -> String? {
        guard !path.isEmpty, let data = try? Data(contentsOf: URL(fileURLWithPath: path)) else {
            return nil
        }
        let digest = SHA256.hash(data: data)
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    static func primeRuntimeIdentity() {
        _ = runtimeStartedAtEpoch
        _ = runtimeExecutablePath
        _ = loadedBinarySha256
    }

    static func buildRuntimeInfoReport(
        executablePath: String = runtimeExecutablePath,
        loadedSha: String? = loadedBinarySha256
    ) -> RuntimeInfoDTO {
        let diskSha = sha256File(atPath: executablePath)
        let isStale: Bool = {
            guard let loaded = loadedSha, let disk = diskSha else {
                return loadedSha != diskSha
            }
            return loaded != disk
        }()
        return RuntimeInfoDTO(
            ok: true,
            action: "runtime-info",
            pid: ProcessInfo.processInfo.processIdentifier,
            startedAt: runtimeStartedAtEpoch,
            executablePath: executablePath,
            bundlePath: runtimeBundlePath,
            loadedBinarySha256: loadedSha,
            onDiskBinarySha256: diskSha,
            stale: isStale,
            capabilities: runtimeCapabilities,
            permissions: Permissions.check(prompt: false)
        )
    }
    static func encodeJSON<T: Encodable>(_ value: T) -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(value), let text = String(data: data, encoding: .utf8) {
            return text + "\n"
        }
        return "{}\n"
    }

    /// 需要消费紧随其后 1 个值参数的选项集合，按位置解析，防止 --text 等正文值中出现 "--allow-flash" / "--dry-run" 被误判为开关
    private static var valueFlags: Set<String> { DesktopActor.cliValueFlags }

    static func preflightCheck(_ args: [String], enqueuedAt: Date = Date(), isClientDisconnected: (() -> Bool)? = nil) -> GUIRPCResponse? {
        guard let cmd = args.first, cmd == "bg-send" || cmd == "launch-app" || cmd == "retract-residue" else {
            return nil
        }
        let ctrl = DesktopActor.parseExecutionControlArgs(args)
        let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
            timeoutSeconds: ctrl.timeoutSeconds,
            deadlineEpoch: ctrl.deadlineEpoch,
            now: enqueuedAt
        )
        guard let stop = DesktopActor.evaluatePreflightStopReason(
            deadline: effectiveDeadline,
            cancelFile: ctrl.cancelFilePath,
            callerPid: ctrl.callerPid,
            shouldCancel: nil,
            isClientDisconnected: isClientDisconnected
        ) else {
            return nil
        }
        let out = DesktopActor.buildPreflightRejectionJSON(
            command: cmd,
            args: args,
            stop: stop,
            enqueuedAt: enqueuedAt
        )
        return GUIRPCResponse(exitCode: 1, stdout: out)
    }

    static func flagValue(_ args: [String], _ names: String...) -> String? {
        var i = 1
        while i < args.count {
            let arg = args[i]
            if names.contains(arg) {
                return (i + 1 < args.count) ? args[i + 1] : nil
            }
            if valueFlags.contains(arg) {
                i += 2
            } else {
                i += 1
            }
        }
        return nil
    }

    static func hasFlag(_ args: [String], _ names: String...) -> Bool {
        var i = 1
        while i < args.count {
            let arg = args[i]
            if names.contains(arg) {
                return true
            }
            if valueFlags.contains(arg) {
                i += 2
            } else {
                i += 1
            }
        }
        return false
    }

    /// 按位置移除布尔开关（跳过带值参数后的值槽位，防止 --text --direct 等正文被误删或导致后续参数错位）
    static func stripFlag(_ args: [String], _ flag: String) -> (found: Bool, rest: [String]) {
        guard !args.isEmpty else { return (false, args) }
        var found = false
        var out: [String] = [args[0]]
        var i = 1
        while i < args.count {
            let arg = args[i]
            if arg == flag {
                found = true
                i += 1
                continue
            }
            out.append(arg)
            if valueFlags.contains(arg), i + 1 < args.count {
                out.append(args[i + 1])
                i += 2
            } else {
                i += 1
            }
        }
        return (found, out)
    }

    /// 候投派单不产生单向通知的 receipt.json。原派单消息、在途记录和未变化的
    /// 目标转录共同绑定这次尝试，不能用发起方的回传路由替代实际目标。
    private static func preparedRetractApp(
        home: String, id: String, conversation: String, message: String, sessionTitle: String,
        app: String?, file: String?, fullSHA: String, prefixSHA: String, topSHA: String,
        length: Int, paragraphs: [Int], maxAge: Double
    ) -> String? {
        typealias Record = [String: Any]
        let root = URL(fileURLWithPath: home).resolvingSymlinksInPath()
        func record(_ name: String) -> Record? {
            guard let data = try? Data(contentsOf: root.appendingPathComponent(name)) else { return nil }
            return (try? JSONSerialization.jsonObject(with: data)) as? Record
        }
        func isResidue(_ m: Record) -> Bool {
            m["status"] as? String == "unsubmitted_residue" && m["deliveryState"] as? String == "unsubmitted_residue"
                && m["wakeChannel"] as? String == "app" && m["receiptVerified"] as? Bool == false
                && m["autoResendAllowed"] as? Bool == false
        }
        let dir = "dispatches/\(id)"
        let marker = "[synapse:\(id)]\n\n"
        guard id.range(of: "^[a-f0-9]{32}$", options: .regularExpression) != nil,
              conversation.range(of: "^conv-[0-9a-f]{16}$", options: .regularExpression) != nil,
              let t = record("\(dir)/task.json"), t["task"] as? String == id, isResidue(t),
              t["protocol"] as? String == "agent-synapse-v1", t["dispatchUnconfirmedReadonly"] as? Bool == true,
              t["residueObserved"] as? Bool == true, t["submitObserved"] as? Bool == false,
              t["conversationId"] as? String == conversation, t["dispatchMessageId"] as? String == message,
              t["targetAgent"] as? String == "agy", let session = t["targetSession"] as? String,
              UUID(uuidString: session) != nil, let caller = t["callerAgent"] as? String,
              let source = t["callerSession"] as? String, !source.isEmpty,
              t["marker"] as? String == marker, t["expectedSha256"] as? String == fullSHA,
              t["sha256"] as? String == fullSHA, let ts = t["sendAttemptedAt"] as? Double,
              (0...maxAge).contains(Date().timeIntervalSince1970 - ts),
              let attempt = t["lastInFlightAttemptId"] as? String,
              attempt.range(of: "^att-[0-9a-f]{12}$", options: .regularExpression) != nil,
              let proof = t["submitProofFile"] as? String,
              // 证明文件必须不存在。只解析现存父目录，避免 /var 与 /private/var 误判。
              URL(fileURLWithPath: proof).deletingLastPathComponent().resolvingSymlinksInPath().path == root.appendingPathComponent(dir).path,
              URL(fileURLWithPath: proof).lastPathComponent == "submit-proof-\(attempt).json",
              !FileManager.default.fileExists(atPath: proof),
              !FileManager.default.fileExists(atPath: root.appendingPathComponent("\(dir)/receipt.json").path),
              let messages = record("conversations/\(conversation).json")?["messages"] as? [Record] else { return nil }
        let matching = messages.filter { $0["messageId"] as? String == message }
        guard matching.count == 1, let m = matching.first, isResidue(m),
              m["receiptAnchor"] == nil || m["receiptAnchor"] is NSNull,
              m["taskId"] as? String == id, m["conversationId"] as? String == conversation,
              m["kind"] as? String == "task_dispatch", m["to"] as? String == "agy:\(session)",
              m["from"] as? String == "\(caller):\(source)",
              let route = m["routePolicy"] as? Record, route["agent"] as? String == "agy",
              route["allowed"] as? Bool == true, route["effectiveMode"] as? String == "app",
              let boundApp = route["effectiveApp"] as? String, !boundApp.isEmpty, app == boundApp,
              let claim = t["lastInFlightClaimId"] as? String,
              let flight = record("receipt_inflight.json")?[claim] as? Record,
              flight["agent"] as? String == "agy", flight["session"] as? String == session,
              flight["sha256"] as? String == fullSHA, let store = flight["storeId"] as? String,
              let base = t["receiptBaseline"] as? Record, base["available"] as? Bool == true,
              base["agent"] as? String == "agy", base["session"] as? String == session,
              base["storeId"] as? String == store, let fp = base["storeFingerprint"] as? Record,
              let track = base["baseline"] as? Record, let path = track["transcript"] as? String else { return nil }
        let brain = ProcessInfo.processInfo.environment["AGY_BRAIN_DIR"] ?? NSHomeDirectory() + "/.gemini/antigravity/brain"
        let transcript = URL(fileURLWithPath: brain).resolvingSymlinksInPath()
            .appendingPathComponent("\(session)/.system_generated/logs/transcript_full.jsonl")
        guard URL(fileURLWithPath: path).resolvingSymlinksInPath().path == transcript.path,
              let attrs = try? FileManager.default.attributesOfItem(atPath: path),
              let size = fp["size"] as? NSNumber, attrs[.size] as? NSNumber == size,
              let inode = fp["ino"] as? NSNumber, attrs[.systemFileNumber] as? NSNumber == inode,
              DispatchTaskSummary.resolveParticipantDisplayTitle(agent: "agy", sessionId: session) == sessionTitle,
              let file, URL(fileURLWithPath: file).lastPathComponent.hasPrefix(".retract-"),
              URL(fileURLWithPath: file).resolvingSymlinksInPath().deletingLastPathComponent().path == root.path,
              let input = try? FileManager.default.attributesOfItem(atPath: file),
              input[.type] as? FileAttributeType == .typeRegular, input[.posixPermissions] as? Int == 0o600,
              let raw = try? Data(contentsOf: URL(fileURLWithPath: file)), let text = String(data: raw, encoding: .utf8),
              text.hasPrefix(marker), length > marker.count, text.count >= length,
              AXTreeReader.sha256Hex(text) == fullSHA,
              AXTreeReader.sha256Hex(String(text.dropFirst(marker.count))) == m["bodySha256"] as? String else { return nil }
        let prefix = String(text.prefix(length))
        guard !prefix.contains("\r"), prefixSHA == topSHA, AXTreeReader.sha256Hex(prefix) == prefixSHA,
              prefix.components(separatedBy: "\n").map(\.count) == paragraphs else { return nil }
        return boundApp
    }

    /// 单向消息始终要求原任务与独立回执，不能套用派单核验。
    private static func verifyRetractReceiptBinding(
        synapseHome: String,
        receiptId: String,
        conversationId: String,
        messageId: String,
        expectedFullSha256: String,
        requestedAppName: String?,
        maxAgeSeconds: Double
    ) -> (ok: Bool, detail: String, boundAppName: String?) {
        let cleanRid = receiptId.trimmingCharacters(in: .whitespacesAndNewlines)
        let validRid: Bool = {
            if cleanRid.hasPrefix("send-") {
                let s = String(cleanRid.dropFirst(5))
                return s.count == 12 && s.unicodeScalars.allSatisfy { ($0.value >= 48 && $0.value <= 57) || ($0.value >= 97 && $0.value <= 102) }
            }
            return cleanRid.count == 32 && cleanRid.unicodeScalars.allSatisfy { ($0.value >= 48 && $0.value <= 57) || ($0.value >= 97 && $0.value <= 102) }
        }()
        guard validRid else { return (false, "invalid_receipt_id", nil) }

        let normFull = expectedFullSha256.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard normFull.count == 64 && normFull.unicodeScalars.allSatisfy({ ($0.value >= 48 && $0.value <= 57) || ($0.value >= 97 && $0.value <= 102) }) else {
            return (false, "invalid_full_sha256", nil)
        }

        let dispatchesDir = (synapseHome as NSString).appendingPathComponent("dispatches")
        let recDir = (dispatchesDir as NSString).appendingPathComponent(cleanRid)
        let tPath = (recDir as NSString).appendingPathComponent("task.json")
        let rPath = (recDir as NSString).appendingPathComponent("receipt.json")
        guard let tData = try? Data(contentsOf: URL(fileURLWithPath: tPath)),
              let rData = try? Data(contentsOf: URL(fileURLWithPath: rPath)) else {
            return (false, "retract_blocked_missing_receipt_record", nil)
        }
        guard let trec = (try? JSONSerialization.jsonObject(with: tData)) as? [String: Any],
              let rrec = (try? JSONSerialization.jsonObject(with: rData)) as? [String: Any] else {
            return (false, "retract_blocked_corrupt_receipt_record", nil)
        }

        guard (trec["task"] as? String) == cleanRid, (rrec["receiptId"] as? String) == cleanRid else {
            return (false, "retract_blocked_receipt_id_mismatch", nil)
        }
        guard (trec["status"] as? String) == "unsubmitted_residue",
              (trec["deliveryState"] as? String) == "unsubmitted_residue" else {
            return (false, "retract_blocked_not_unsubmitted_residue", nil)
        }
        guard (rrec["status"] as? String) == "unsubmitted_residue" else {
            return (false, "retract_blocked_receipt_status_not_residue", nil)
        }
        guard (trec["receiptVerified"] as? Bool) == false,
              (trec["submitObserved"] as? Bool) == false,
              (rrec["submitObserved"] as? Bool) == false else {
            return (false, "retract_blocked_already_submitted_or_verified", nil)
        }
        guard (trec["autoResendAllowed"] as? Bool) == false,
              (rrec["autoResendAllowed"] as? Bool) != true else {
            return (false, "retract_blocked_unexpected_resend_flag", nil)
        }
        guard (trec["conversationId"] as? String) == conversationId,
              (rrec["conversationId"] as? String) == conversationId else {
            return (false, "retract_blocked_conversation_mismatch", nil)
        }
        guard (trec["messageId"] as? String) == messageId,
              (rrec["messageId"] as? String) == messageId else {
            return (false, "retract_blocked_message_id_mismatch", nil)
        }
        guard ((trec["expectedSha256"] as? String)?.lowercased()) == normFull,
              ((rrec["expectedSha256"] as? String)?.lowercased()) == normFull else {
            return (false, "retract_blocked_full_sha256_mismatch", nil)
        }
        let updatedTs = (trec["updatedAt"] as? NSNumber)?.doubleValue
            ?? (trec["createdAt"] as? NSNumber)?.doubleValue
            ?? 0.0
        let age = Date().timeIntervalSince1970 - updatedTs
        guard updatedTs > 0 && age <= maxAgeSeconds && age >= -300.0 else {
            return (false, "retract_blocked_expired_receipt", nil)
        }

        let rp = (trec["routePolicy"] as? [String: Any]) ?? [:]
        let effMode = ((rp["effectiveMode"] as? String) ?? (trec["resolvedWakeMode"] as? String) ?? (trec["wakeMode"] as? String) ?? "").lowercased()
        let wakeChan = ((rrec["wakeChannel"] as? String) ?? "").lowercased()
        let savedApp = ((rp["effectiveApp"] as? String) ?? (rp["configuredApp"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard effMode == "app", wakeChan == "app", !savedApp.isEmpty else {
            return (false, "retract_blocked_route_not_app", nil)
        }
        if let reqApp = requestedAppName?.trimmingCharacters(in: .whitespacesAndNewlines), !reqApp.isEmpty {
            guard reqApp.lowercased() == savedApp.lowercased() else {
                return (false, "retract_blocked_app_override_forbidden", nil)
            }
        }
        return (true, "ok", savedApp)
    }

    static func usageText() -> String {
        """
        synapse-gui — Agent Synapse 零依赖原生 macOS 桌面操控引擎

        用法：
          synapse-gui check-permissions [--prompt]
          synapse-gui runtime-info
          synapse-gui idle-seconds
          synapse-gui wait-idle [--min-seconds <秒，默认2.0>] [--timeout <秒，默认10.0>]
          synapse-gui windows [--app <名称>] [--title <子串>] [--all]
          synapse-gui tree --app <名称> [--pid <PID>] [--window <标题子串>] [--depth <N>] [--max-nodes <N>] [--only-interactive]
          synapse-gui draft-check --app <名称> [--pid <PID>] [--window <标题子串>]
          synapse-gui bg-send --app <名称> [--pid <PID>] [--window <标题子串>] (--text <内容> | --file <路径>) [--dry-run] [--timeout <秒>] [--deadline-epoch <Unix秒>] [--cancel-file <路径>] [--caller-pid <PID>]
          synapse-gui retract-residue --receipt-id <send-*|task-id> --conversation-id <conv-*> --message-id <msg-*> --app <名称> --session <会话标题> --expected-full-sha256 <64hex> --expected-sha256 <64hex> --expected-text-len <N> --expected-top-sha256 <64hex> --expected-paragraph-lengths <csv> --max-age <秒> (--claim-token <唯一凭据> | --dry-run)
          synapse-gui launch-app --app <名称> [--app-path <路径>] [--wait-window <秒>] [--wait-composer] [--no-flash] [--deadline-epoch <Unix秒>] [--cancel-file <路径>] [--caller-pid <PID>]
          synapse-gui screenshot [--window <windowId> | --display <0..N>] --out <png路径>
          synapse-gui focus --app <名称> [--pid <PID>] [--title <标题子串>]
          synapse-gui paste (--text <内容> | --file <路径> | --stdin) [--no-restore-clipboard]
          synapse-gui click --x <X> --y <Y> [--right] [--double]
          synapse-gui key <组合键，如 return / cmd+return / cmd+v> [--app <名称> | --pid <PID>]
          synapse-gui --selftest
        """ + "\n"
    }

    static func execute(_ args: [String]) -> GUIRPCResponse {
        guard let command = args.first else {
            return GUIRPCResponse(exitCode: 0, stdout: usageText())
        }

        switch command {
        case "--help", "-h", "help":
            return GUIRPCResponse(exitCode: 0, stdout: usageText())

        case "check-permissions":
            let report = Permissions.check(prompt: hasFlag(args, "--prompt"))
            return GUIRPCResponse(exitCode: report.ready ? 0 : 1, stdout: encodeJSON(report))

        case "runtime-info":
            let info = buildRuntimeInfoReport()
            return GUIRPCResponse(exitCode: 0, stdout: encodeJSON(info))

        case "idle-seconds":
            return GUIRPCResponse(exitCode: 0, stdout: encodeJSON(IdleDetector.reportNow()))

        case "wait-idle":
            let minSec = flagValue(args, "--min-seconds", "--min").flatMap(Double.init) ?? 2.0
            let timeout = flagValue(args, "--timeout").flatMap(Double.init) ?? 10.0
            let report = IdleDetector.waitUntilIdle(minIdle: minSec, timeout: timeout)
            return GUIRPCResponse(exitCode: report.ok ? 0 : 1, stdout: encodeJSON(report))

        case "windows":
            let list = WindowInspector.list(
                appFilter: flagValue(args, "--app", "-a"),
                titleFilter: flagValue(args, "--title", "-t"),
                includeEmptyTitle: hasFlag(args, "--all")
            )
            return GUIRPCResponse(exitCode: 0, stdout: encodeJSON(list))

        case "tree":
            let appName = flagValue(args, "--app", "-a")
            let pid = flagValue(args, "--pid").flatMap(Int32.init)
            guard let app = WindowInspector.resolveApp(name: appName, pid: pid) else {
                let err = ActionResultDTO(ok: false, action: "tree", detail: "app_not_running", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(err))
            }
            let depth = flagValue(args, "--depth").flatMap(Int.init) ?? 6
            let maxNodes = flagValue(args, "--max-nodes").flatMap(Int.init) ?? 200
            let nodes = AXTreeReader.readAppTree(
                pid: app.processIdentifier,
                windowTitle: flagValue(args, "--window", "--title"),
                maxDepth: depth,
                maxNodes: maxNodes,
                onlyInteractive: hasFlag(args, "--only-interactive")
            )
            return GUIRPCResponse(exitCode: 0, stdout: encodeJSON(nodes))

        case "draft-check":
            let appName = flagValue(args, "--app", "-a")
            let pid = flagValue(args, "--pid").flatMap(Int32.init)
            guard let app = WindowInspector.resolveApp(name: appName, pid: pid) else {
                let err = ActionResultDTO(ok: false, action: "draft-check", detail: "app_not_running", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(err))
            }
            let result = AXTreeReader.checkDrafts(
                appName: app.localizedName ?? appName ?? "",
                pid: app.processIdentifier,
                windowTitle: flagValue(args, "--window", "--title")
            )
            return GUIRPCResponse(exitCode: result.ok ? 0 : 1, stdout: encodeJSON(result))

        case "bg-send":
            let rpcCtx = GUIRPCExecutionContext.current
            let enqueuedAt = rpcCtx?.enqueuedAt ?? Date()
            let clientDisconnected: (() -> Bool)? = rpcCtx.map { ctx in { ctx.isClientDisconnected() } }
            if let rejected = preflightCheck(args, enqueuedAt: enqueuedAt, isClientDisconnected: clientDisconnected) {
                return rejected
            }
            let appName = flagValue(args, "--app", "-a")
            let pid = flagValue(args, "--pid").flatMap(Int32.init)
            guard let app = WindowInspector.resolveApp(name: appName, pid: pid) else {
                let err = ActionResultDTO(ok: false, action: "bg-send", detail: "app_not_running", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(err))
            }
            let dryRun = hasFlag(args, "--dry-run")
            let text: String
            if let inline = flagValue(args, "--text") {
                text = inline
            } else if let path = flagValue(args, "--file", "-f"),
                      let loaded = try? String(contentsOfFile: path, encoding: .utf8) {
                text = loaded
            } else if dryRun {
                text = ""
            } else {
                let err = ActionResultDTO(ok: false, action: "bg-send", detail: "missing_text_source", app: app.localizedName, pid: app.processIdentifier, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let noFlash = hasFlag(args, "--no-flash")
            let minIdle = flagValue(args, "--min-idle").flatMap(Double.init) ?? 0.0
            let strictAtomic = hasFlag(args, "--strict-atomic")
            let timeoutSec = flagValue(args, "--timeout").flatMap(Double.init)
            let deadlineEpoch = flagValue(args, "--deadline-epoch").flatMap(Double.init)
            let cancelFile = flagValue(args, "--cancel-file")
            let callerPid = flagValue(args, "--caller-pid").flatMap(Int32.init)
            let attemptId = flagValue(args, "--attempt-id")
            let submitProofFile = flagValue(args, "--submit-proof-file")
            let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
                timeoutSeconds: timeoutSec,
                deadlineEpoch: deadlineEpoch,
                now: enqueuedAt
            )
            let res = DesktopActor.deliverBackgroundMessage(
                appName: app.localizedName ?? appName ?? "",
                pid: app.processIdentifier,
                windowTitle: flagValue(args, "--window", "--title"),
                sessionTitle: flagValue(args, "--session-title", "--session"),
                text: text,
                dryRun: dryRun,
                allowFlash: !noFlash && hasFlag(args, "--allow-flash"),
                noSubmit: hasFlag(args, "--no-submit"),
                minIdleSeconds: minIdle,
                strictAtomic: strictAtomic,
                timeoutSeconds: nil,
                deadlineDate: effectiveDeadline,
                deadlineEpoch: nil,
                cancelFilePath: cancelFile,
                callerPid: callerPid,
                shouldCancel: nil,
                isClientDisconnected: clientDisconnected,
                attemptId: attemptId,
                submitProofFile: submitProofFile
            )
            // 若目标进程在 resolveApp 之后、读窗之前刚退出，归并为 app_not_running，交由外层按统一冷启动门禁处理
            if !res.ok && res.detail == "no_ax_windows"
                && (app.isTerminated || !WindowInspector.isPidAlive(app.processIdentifier)) {
                let vanished = ActionResultDTO(ok: false, action: "bg-send", detail: "app_not_running", app: appName, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(vanished))
            }
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "retract-residue":
            let rpcCtx = GUIRPCExecutionContext.current
            let enqueuedAt = rpcCtx?.enqueuedAt ?? Date()
            let clientDisconnected: (() -> Bool)? = rpcCtx.map { ctx in { ctx.isClientDisconnected() } }
            if let rejected = preflightCheck(args, enqueuedAt: enqueuedAt, isClientDisconnected: clientDisconnected) {
                return rejected
            }
            let appName = flagValue(args, "--app", "-a")
            let pid = flagValue(args, "--pid").flatMap(Int32.init)
            guard let receiptId = flagValue(args, "--receipt-id"), !receiptId.isEmpty,
                  let conversationId = flagValue(args, "--conversation-id"), !conversationId.isEmpty,
                  let messageId = flagValue(args, "--message-id"), !messageId.isEmpty,
                  let sessTitle = flagValue(args, "--session-title", "--session"), !sessTitle.isEmpty,
                  let expFullSha = flagValue(args, "--expected-full-sha256"), !expFullSha.isEmpty,
                  let expSha = flagValue(args, "--expected-sha256"), !expSha.isEmpty,
                  let expTopSha = flagValue(args, "--expected-top-sha256"), !expTopSha.isEmpty,
                  let expLenStr = flagValue(args, "--expected-text-len"), let expLen = Int(expLenStr), expLen > 0,
                  let rawCsv = flagValue(args, "--expected-paragraph-lengths"), !rawCsv.isEmpty,
                  let maxAgeStr = flagValue(args, "--max-age"), let maxAge = Double(maxAgeStr), maxAge.isFinite, maxAge > 0 else {
                let err = ActionResultDTO(ok: false, action: "retract-residue", detail: "missing_required_retract_proof", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let dryRun = hasFlag(args, "--dry-run")
            let claimToken = flagValue(args, "--claim-token") ?? ""
            let reauthorized = flagValue(args, "--reauthorize-focus-abort")
            let startCaret = hasFlag(args, "--reauthorize-start-caret")
            if (hasFlag(args, "--reauthorize-focus-abort") || startCaret) && (reauthorized == nil || receiptId.count != 32)
                || (startCaret && hasFlag(args, "--visit-in-background")) {
                let err = ActionResultDTO(ok: false, action: "retract-residue", detail: "retract_focus_abort_proof_invalid", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            if !dryRun && claimToken.isEmpty {
                let err = ActionResultDTO(ok: false, action: "retract-residue", detail: "missing_claim_token", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let paraParts = rawCsv.split(separator: ",").map { String($0).trimmingCharacters(in: .whitespaces) }
            let expParaLens = paraParts.compactMap(Int.init)
            if expParaLens.isEmpty || expParaLens.count != paraParts.count || expParaLens.contains(where: { $0 < 0 }) {
                let err = ActionResultDTO(ok: false, action: "retract-residue", detail: "invalid_expected_paragraph_lengths", app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }

            // 底层原生入口同样强制只读核验原失败单与保存路由，绝不提供无回执随意清理捷径
            let synHome: String = {
                if let env = ProcessInfo.processInfo.environment["SYNAPSE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !env.isEmpty {
                    return env
                }
                return (NSHomeDirectory() as NSString).appendingPathComponent(".agent-synapse")
            }()
            let prepared = receiptId.count == 32
            func dispatchApp() -> String? {
                guard pid == nil else { return nil }
                return preparedRetractApp(
                    home: synHome, id: receiptId, conversation: conversationId, message: messageId,
                    sessionTitle: sessTitle, app: appName, file: flagValue(args, "--file"),
                    fullSHA: expFullSha, prefixSHA: expSha, topSHA: expTopSha, length: expLen,
                    paragraphs: expParaLens, maxAge: maxAge)
            }
            let receiptCheck: (ok: Bool, detail: String, boundAppName: String?)
            if prepared {
                let bound = dispatchApp()
                receiptCheck = (bound != nil, "retract_blocked_prepared_dispatch_mismatch", bound)
            } else {
                receiptCheck = verifyRetractReceiptBinding(
                    synapseHome: synHome, receiptId: receiptId, conversationId: conversationId,
                    messageId: messageId, expectedFullSha256: expFullSha, requestedAppName: appName,
                    maxAgeSeconds: maxAge)
            }
            guard receiptCheck.ok, let boundAppName = receiptCheck.boundAppName else {
                let err = ActionResultDTO(ok: false, action: "retract-residue", detail: receiptCheck.detail, app: appName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(err))
            }

            guard let app = WindowInspector.resolveApp(name: boundAppName, pid: pid) else {
                let err = ActionResultDTO(ok: false, action: "retract-residue", detail: "app_not_running", app: boundAppName, pid: pid, path: nil)
                return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(err))
            }
            let timeoutSec = flagValue(args, "--timeout").flatMap(Double.init)
            let deadlineEpoch = flagValue(args, "--deadline-epoch").flatMap(Double.init)
            let cancelFile = flagValue(args, "--cancel-file")
            let callerPid = flagValue(args, "--caller-pid").flatMap(Int32.init)
            let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
                timeoutSeconds: timeoutSec,
                deadlineEpoch: deadlineEpoch,
                now: enqueuedAt
            )
            let claimDir = (synHome as NSString).appendingPathComponent("retract-claims")
            let res = DesktopActor.retractExactResidue(
                appName: app.localizedName ?? boundAppName,
                pid: app.processIdentifier,
                windowTitle: flagValue(args, "--window", "--title"),
                sessionTitle: sessTitle,
                receiptId: receiptId,
                conversationId: conversationId,
                messageId: messageId,
                expectedFullSha256: expFullSha,
                expectedSha256: expSha,
                expectedTextLen: expLen,
                expectedTopSha256: expTopSha,
                expectedParagraphLengths: expParaLens,
                claimDir: claimDir,
                claimToken: claimToken,
                reauthorizedFocusAbort: reauthorized,
                reauthorizedStartCaret: startCaret,
                visitInBackground: hasFlag(args, "--visit-in-background"),
                dryRun: dryRun,
                requireBackground: true,
                timeoutSeconds: nil,
                deadlineDate: effectiveDeadline,
                deadlineEpoch: nil,
                cancelFilePath: cancelFile,
                callerPid: callerPid,
                shouldCancel: prepared ? { dispatchApp() != boundAppName } : nil,
                isClientDisconnected: clientDisconnected
            )
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "launch-app":
            guard let appName = flagValue(args, "--app", "-a"), !appName.isEmpty else {
                let err = ActionResultDTO(ok: false, action: "launch-app", detail: "missing_--app", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let rpcCtx = GUIRPCExecutionContext.current
            let enqueuedAt = rpcCtx?.enqueuedAt ?? Date()
            let clientDisconnected: (() -> Bool)? = rpcCtx.map { ctx in { ctx.isClientDisconnected() } }
            if let rejected = preflightCheck(args, enqueuedAt: enqueuedAt, isClientDisconnected: clientDisconnected) {
                return rejected
            }
            let appPath = flagValue(args, "--app-path")
            let waitSec = flagValue(args, "--wait-window").flatMap(Double.init) ?? 25.0
            let forceNoFlash = hasFlag(args, "--no-flash")
            let explicitActivate = !forceNoFlash && hasFlag(args, "--activate")
            let noActivate = !explicitActivate
            let allowSelfActivate = !forceNoFlash && (explicitActivate || hasFlag(args, "--allow-self-activate"))
            let winFilter = flagValue(args, "--window", "-w")
            let sessFilter = flagValue(args, "--session-title", "--session")
            let waitComposer = hasFlag(args, "--wait-composer")
            let timeoutSec = flagValue(args, "--timeout").flatMap(Double.init)
            let deadlineEpoch = flagValue(args, "--deadline-epoch").flatMap(Double.init)
            let cancelFile = flagValue(args, "--cancel-file")
            let callerPid = flagValue(args, "--caller-pid").flatMap(Int32.init)
            let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
                timeoutSeconds: timeoutSec,
                deadlineEpoch: deadlineEpoch,
                now: enqueuedAt
            )
            var extraArgs: [String] = []
            if let rawJson = flagValue(args, "--args-json"),
               let data = rawJson.data(using: .utf8),
               let arr = try? JSONSerialization.jsonObject(with: data) as? [String] {
                extraArgs = arr
            }
            let res = DesktopActor.launchApp(
                appName: appName,
                appPath: appPath,
                extraArgs: extraArgs,
                waitWindowSeconds: waitSec,
                noActivate: noActivate,
                allowSelfActivate: allowSelfActivate,
                windowTitle: winFilter,
                sessionTitle: sessFilter,
                waitComposer: waitComposer,
                deadlineDate: effectiveDeadline,
                deadlineEpoch: nil,
                cancelFilePath: cancelFile,
                callerPid: callerPid,
                shouldCancel: nil,
                isClientDisconnected: clientDisconnected
            )
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "screenshot":
            guard let out = flagValue(args, "--out", "-o") else {
                let err = ActionResultDTO(ok: false, action: "screenshot", detail: "missing_--out", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let wid = flagValue(args, "--window", "-w").flatMap(UInt32.init)
            let disp = flagValue(args, "--display", "-d").flatMap(Int.init)
            let res = DesktopActor.screenshot(windowId: wid, displayIndex: disp, outPath: out)
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "focus":
            let res = DesktopActor.focus(
                appName: flagValue(args, "--app", "-a"),
                pid: flagValue(args, "--pid").flatMap(Int32.init),
                titleContains: flagValue(args, "--title", "--window")
            )
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "paste":
            let text: String?
            if let inline = flagValue(args, "--text") {
                text = inline
            } else if let path = flagValue(args, "--file", "-f") {
                text = try? String(contentsOfFile: path, encoding: .utf8)
            } else if hasFlag(args, "--stdin") {
                let data = FileHandle.standardInput.readDataToEndOfFile()
                text = String(data: data, encoding: .utf8)
            } else {
                text = nil
            }
            guard let text else {
                let err = ActionResultDTO(ok: false, action: "paste", detail: "missing_text_source", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let res = DesktopActor.pasteText(text, preserveClipboard: !hasFlag(args, "--no-restore-clipboard"))
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "click":
            guard let x = flagValue(args, "--x").flatMap(Double.init),
                  let y = flagValue(args, "--y").flatMap(Double.init) else {
                let err = ActionResultDTO(ok: false, action: "click", detail: "missing_x_or_y", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let res = DesktopActor.click(x: x, y: y, right: hasFlag(args, "--right"), doubleClick: hasFlag(args, "--double"))
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "key":
            guard args.count >= 2 else {
                let err = ActionResultDTO(ok: false, action: "key", detail: "missing_key_combo", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let targetApp = flagValue(args, "--app", "-a")
            let targetPid = flagValue(args, "--pid").flatMap(Int32.init)
            let res: ActionResultDTO
            if targetApp != nil || targetPid != nil {
                guard let app = WindowInspector.resolveApp(name: targetApp, pid: targetPid) else {
                    let err = ActionResultDTO(ok: false, action: "key", detail: "app_not_running", app: targetApp, pid: targetPid, path: nil)
                    return GUIRPCResponse(exitCode: 1, stdout: encodeJSON(err))
                }
                res = DesktopActor.sendKeyToPid(args[1], pid: app.processIdentifier)
            } else {
                res = DesktopActor.sendKey(args[1])
            }
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "jump-session":
            guard let app = flagValue(args, "--app", "-a") else {
                let err = ActionResultDTO(ok: false, action: "jump-session", detail: "missing_app", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let res = AXTreeReader.jumpToSession(appName: app, sessionTitle: flagValue(args, "--session", "--title"))
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "terminal-run":
            guard let app = flagValue(args, "--app", "-a"),
                  let cmd = flagValue(args, "--cmd", "--command") else {
                let err = ActionResultDTO(ok: false, action: "terminal-run", detail: "missing_app_or_cmd", app: nil, pid: nil, path: nil)
                return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
            }
            let res = AXTreeReader.openTerminalNewTabAndRun(appName: app, command: cmd)
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "notify":
            let title = flagValue(args, "--title", "-t") ?? "Agent Synapse"
            let subtitle = flagValue(args, "--subtitle", "-s") ?? ""
            let body = flagValue(args, "--body", "-b") ?? ""
            let taskId = flagValue(args, "--task")
            let identifier = flagValue(args, "--id")
            let res = SynapseNotificationCenter.shared.post(
                title: title, subtitle: subtitle, body: body, taskId: taskId, identifier: identifier
            )
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        case "dismiss-notify":
            let identifier = flagValue(args, "--id") ?? ""
            let res = SynapseNotificationCenter.shared.dismiss(identifier: identifier)
            return GUIRPCResponse(exitCode: res.ok ? 0 : 1, stdout: encodeJSON(res))

        default:
            let err = ActionResultDTO(ok: false, action: command, detail: "unknown_command", app: nil, pid: nil, path: nil)
            return GUIRPCResponse(exitCode: 2, stdout: encodeJSON(err))
        }
    }
}

// MARK: - 离线自测

enum SynapseNativeSelfTest {
    static func run() -> Int32 {
        var failed = 0
        func check(_ name: String, _ ok: Bool, _ detail: String = "") {
            print(ok ? "[PASS] \(name)" : "[FAIL] \(name)\(detail.isEmpty ? "" : " -- \(detail)")")
            if !ok { failed += 1 }
        }

        // --selftest 与 bg-send 共用应用包入口，命令进程不应成为第二个 Dock 应用。
        check("command_process_off_dock", NSRunningApplication.current.activationPolicy != .regular)

        // 1. 组合键解析
        do {
            let cmdV = KeySpec.parse("cmd+v")
            let cmdEnter = KeySpec.parse("Cmd+Return")
            let shiftCtrlP = KeySpec.parse("ctrl+shift+p")
            let invalid = KeySpec.parse("cmd+nonexistent")
            let dupKey = KeySpec.parse("a+b")
            check("parse_key_combos",
                  cmdV?.flags == .maskCommand
                  && cmdEnter?.flags == .maskCommand
                  && shiftCtrlP?.flags == [.maskControl, .maskShift]
                  && invalid == nil && dupKey == nil)
        }

        // 2. 窗口过滤
        do {
            let w1 = WindowDTO(windowId: 1, pid: 100, app: "Antigravity", title: "demo-workspace - Antigravity",
                               frame: RectDTO(CGRect(x: 0, y: 0, width: 1200, height: 800)), layer: 0, isOnScreen: true, displayIndex: 0)
            let w2 = WindowDTO(windowId: 2, pid: 101, app: "ZCode", title: "sample-project",
                               frame: RectDTO(CGRect(x: 100, y: 100, width: 1000, height: 700)), layer: 0, isOnScreen: true, displayIndex: 1)
            check("window_filter_matching",
                  WindowInspector.matches(w1, appFilter: "antigravity", titleFilter: "demo-workspace")
                  && !WindowInspector.matches(w1, appFilter: "zcode", titleFilter: nil)
                  && WindowInspector.matches(w2, appFilter: "ZCode", titleFilter: "sample"))
        }

        // 3. AX 文本截断保护
        do {
            check("ax_text_truncate",
                  AXTreeReader.truncate("hello", limit: 10) == "hello"
                  && AXTreeReader.truncate("0123456789abcdef", limit: 6) == "01234…")
        }

        // 4. 独立命名剪贴板快照保存与无损还原
        do {
            let pb = NSPasteboard(name: NSPasteboard.Name("local.agent-synapse.selftest.\(ProcessInfo.processInfo.processIdentifier)"))
            pb.clearContents()
            pb.setString("original-clipboard-中文内容", forType: .string)
            let snap = ClipboardSnapshot.capture(from: pb)
            pb.clearContents()
            pb.setString("temporary-dispatch-body", forType: .string)
            snap.restore(to: pb)
            let restored = pb.string(forType: .string)
            pb.releaseGlobally()
            check("clipboard_snapshot_restore", restored == "original-clipboard-中文内容")
        }

        // 5. 键鼠空闲等待逻辑
        do {
            let immediate = IdleDetector.waitUntilIdle(minIdle: 2.0, timeout: 1.0) { (3.5, 4.0, 3.5) }
            let busy = IdleDetector.waitUntilIdle(minIdle: 2.0, timeout: 0.25) { (0.1, 0.1, 0.2) }
            check("idle_wait_and_busy_timeout",
                  immediate.ok && !immediate.timedOut && immediate.idleSeconds == 3.5
                  && !busy.ok && busy.timedOut)
        }

        // 6. 本地 GUIServer Unix Socket 转发端到端验证
        do {
            let sock = "/tmp/synapse-gui-selftest-\(ProcessInfo.processInfo.processIdentifier).sock"
            let server = GUIServer(socketPath: sock) { reqArgs in
                CommandDispatcher.execute(reqArgs)
            }
            let started = server.start()
            var resp: GUIRPCResponse?
            let done = DispatchSemaphore(value: 0)
            DispatchQueue.global().async {
                resp = GUIClient.send(["idle-seconds"], socketPath: sock)
                done.signal()
            }
            let deadline = Date().addingTimeInterval(2.0)
            while done.wait(timeout: .now()) != .success && Date() < deadline {
                RunLoop.current.run(until: Date().addingTimeInterval(0.02))
            }
            server.stop()
            check("gui_unix_socket_daemon_roundtrip",
                  started && resp?.exitCode == 0 && (resp?.stdout.contains("idleSeconds") ?? false))
        }

        // 7. 控制台配置存储、本机已装过滤与中英文双语切换验证
        do {
            let tmpHome = "/tmp/synapse-store-selftest-\(ProcessInfo.processInfo.processIdentifier)"
            setenv("SYNAPSE_HOME", tmpHome, 1)
            LocalEnvironmentDetector.invalidateCache()
            let agyAvail = SynapseConfigStore.availableModes(for: "agy")
            let targetAgyMode = agyAvail.contains("cli") ? "cli" : "notify"
            SynapseConfigStore.setMode(agentId: "agy", mode: targetAgyMode)

            let codexInstalled = SynapseConfigStore.installedApps(for: "codex")
            let targetCodexApp = codexInstalled.last ?? "Terminal"
            SynapseConfigStore.setApp(agentId: "codex", appName: targetCodexApp)
            // 验证未安装的 App 不会出现在候选中
            let noBogusApp = !codexInstalled.contains("NonExistentAppXYZ")

            SynapseConfigStore.setIdleThresholds(minIdle: 3.5, timeout: 20.0)
            SynapseConfigStore.setLanguage("en")
            let enLabel = L10n.modeLabel("app")
            let toggled = SynapseConfigStore.toggleLanguage()
            let zhLabel = L10n.modeLabel("app")

            let zcodeAvail = SynapseConfigStore.availableModes(for: "zcode")
            let cycled = SynapseConfigStore.cycleMode(for: "zcode")
            let expectedNextZcode = zcodeAvail.count > 1 ? zcodeAvail[1] : (zcodeAvail.first ?? "notify")

            SynapseConfigStore.setACPCommand(agentId: "claude", commandLine: "acpx claude")
            let acpCmd = SynapseConfigStore.currentACPCommand(for: "claude")
            let mcpJSON = SynapseConfigStore.mcpConfigSnippet()
            let sanitized = DispatchTaskSummary.sanitizeSingleLineTitle("# Files mentioned by the user:\n\n## codex-clipboard\n更多正文")
            let ok = SynapseConfigStore.currentMode(for: "agy") == targetAgyMode
                && SynapseConfigStore.currentApp(for: "codex") == targetCodexApp
                && noBogusApp
                && SynapseConfigStore.minIdleSeconds() == 3.5
                && SynapseConfigStore.idleTimeoutSeconds() == 20.0
                && enLabel == "Visible App"
                && toggled == .zh
                && zhLabel == "原窗口 App"
                && cycled == expectedNextZcode
                && acpCmd == "acpx claude"
                && mcpJSON.contains("\"agent-synapse\"")
                && sanitized == "codex-clipboard"
            try? FileManager.default.removeItem(atPath: tmpHome)
            unsetenv("SYNAPSE_HOME")
            check("config_store_and_bilingual_roundtrip", ok)
        }

        // 8. 只读环境探测
        do {
            let perms = Permissions.check(prompt: false)
            let idle = IdleDetector.reportNow()
            let wins = WindowInspector.list()
            print("probe: ax=\(perms.accessibility) screen=\(perms.screenRecording) idle=\(idle.idleSeconds)s windows=\(wins.count)")
            check("readonly_probe_succeeds", idle.ok)
        }

        // 9. 按位置解析与剥离 CLI 参数，防止正文中的 "--allow-flash" / "--dry-run" / "--no-submit" / "--direct" 被误判或错位
        do {
            let fakeArgs = ["bg-send", "--app", "Antigravity", "--text", "--direct", "--window", "--allow-flash", "--session", "--no-submit"]
            let stripped = CommandDispatcher.stripFlag(fakeArgs, "--direct")
            let ok = !stripped.found
                && CommandDispatcher.flagValue(stripped.rest, "--text") == "--direct"
                && CommandDispatcher.flagValue(stripped.rest, "--window") == "--allow-flash"
                && CommandDispatcher.flagValue(stripped.rest, "--session") == "--no-submit"
                && !CommandDispatcher.hasFlag(stripped.rest, "--allow-flash")
                && !CommandDispatcher.hasFlag(stripped.rest, "--dry-run")
                && !CommandDispatcher.hasFlag(stripped.rest, "--no-submit")
            check("positional_flag_parsing", ok)
        }

        // 10. GUIServer 完整换行帧校验：使用 NSLock 结果容器同步后台 I/O 与主线程 RunLoop 泵送，
        // 分别验证无 0x0A 拒收（rc=2, executed=0）与带 0x0A 执行一次（rc=0, executed=1）
        do {
            final class FrameRoundtripBox: @unchecked Sendable {
                private let lock = NSLock()
                private var done = false
                private var ioOk = false
                private var resp: GUIRPCResponse?

                func complete(ioOk: Bool, resp: GUIRPCResponse?) {
                    lock.lock()
                    self.ioOk = ioOk
                    self.resp = resp
                    self.done = true
                    lock.unlock()
                }

                func snapshot() -> (done: Bool, ioOk: Bool, resp: GUIRPCResponse?) {
                    lock.lock()
                    let out = (done, ioOk, resp)
                    lock.unlock()
                    return out
                }
            }

            let sockPath = "/tmp/synapse-selftest-frame-\(getpid()).sock"
            var executed = 0
            let srv = GUIServer(socketPath: sockPath) { _ in
                executed += 1
                return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true}\n")
            }
            let started = srv.start()

            func roundtrip(payload: String) -> (ok: Bool, resp: GUIRPCResponse?) {
                let box = FrameRoundtripBox()
                DispatchQueue.global(qos: .userInitiated).async {
                    var localDecoded: GUIRPCResponse?
                    var localIoOk = false
                    defer { box.complete(ioOk: localIoOk, resp: localDecoded) }
                    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
                    guard fd >= 0 else { return }
                    defer { close(fd) }
                    var addr = sockaddr_un()
                    addr.sun_family = sa_family_t(AF_UNIX)
                    let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
                    sockPath.withCString { cstr in
                        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                            ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dst in
                                _ = strncpy(dst, cstr, maxLen - 1)
                            }
                        }
                    }
                    let rc = withUnsafePointer(to: &addr) { ptr in
                        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sptr in
                            Darwin.connect(fd, sptr, socklen_t(MemoryLayout<sockaddr_un>.size))
                        }
                    }
                    guard rc == 0 else { return }
                    let bytes = Array(payload.utf8)
                    let w = bytes.withUnsafeBytes { raw -> Int in
                        guard let base = raw.baseAddress else { return -1 }
                        return Darwin.write(fd, base, bytes.count)
                    }
                    guard w == bytes.count else { return }
                    // 只关闭写端，保持读端等待服务端明确回执
                    guard Darwin.shutdown(fd, SHUT_WR) == 0 else { return }
                    var data = Data()
                    var chunk = [UInt8](repeating: 0, count: 1024)
                    while data.count < 65536 {
                        let n = Darwin.read(fd, &chunk, chunk.count)
                        if n <= 0 { break }
                        data.append(contentsOf: chunk[0..<n])
                        if data.contains(0x0A) { break }
                    }
                    localDecoded = try? JSONDecoder().decode(GUIRPCResponse.self, from: data)
                    localIoOk = (localDecoded != nil)
                }
                let deadline = Date().addingTimeInterval(2.5)
                var snap = box.snapshot()
                while !snap.done && Date() < deadline {
                    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
                    snap = box.snapshot()
                }
                return (snap.done && snap.ioOk, snap.resp)
            }

            var frameOk = false
            if started {
                let rawJson = "{\"args\":[\"idle-seconds\"]}"
                let rNoNewline = roundtrip(payload: rawJson)
                let execAfterPartial = executed
                let rWithNewline = roundtrip(payload: rawJson + "\n")
                let execAfterFull = executed
                srv.stop()
                frameOk = rNoNewline.ok
                    && rNoNewline.resp?.exitCode == 2
                    && execAfterPartial == 0
                    && rWithNewline.ok
                    && rWithNewline.resp?.exitCode == 0
                    && execAfterFull == 1
            }
            check("rpc_framing_requires_newline", started && frameOk)
        }

        // 21. 原生通知按唯一 ID 去重、定向撤回临时兜底与测试隔离 sink
        do {
            let (okMem, detailMem) = SynapseNotificationCenter.selfTestDedupAndTargetedDismiss()
            let fm = FileManager.default
            let tmpSink = fm.temporaryDirectory.appendingPathComponent("synapse-notify-sink-\(UUID().uuidString).jsonl")
            let prevSink = getenv("SYNAPSE_NOTIFICATION_SINK").map { String(cString: $0) }
            defer {
                if let old = prevSink { setenv("SYNAPSE_NOTIFICATION_SINK", old, 1) } else { unsetenv("SYNAPSE_NOTIFICATION_SINK") }
                try? fm.removeItem(at: tmpSink)
            }
            setenv("SYNAPSE_NOTIFICATION_SINK", tmpSink.path, 1)
            let p1 = CommandDispatcher.execute(["notify", "--title", "Agent Synapse", "--subtitle", "agy -> codex", "--body", "b1", "--task", "send-111111111111", "--id", "synapse-fallback-send-111111111111-a1"])
            let dBad = CommandDispatcher.execute(["dismiss-notify", "--id", "synapse-explicit-send-111111111111-e1"])
            let dOk = CommandDispatcher.execute(["dismiss-notify", "--id", "synapse-fallback-send-111111111111-a1"])
            let lines = ((try? String(contentsOf: tmpSink, encoding: .utf8)) ?? "").split(separator: "\n")
            let okSink = (p1.exitCode == 0) && (dBad.exitCode == 1) && (dOk.exitCode == 0) && (lines.count == 2)
                && lines[0].contains("synapse-fallback-send-111111111111-a1")
                && lines[1].contains("\"action\":\"dismiss\"")
            check("notification_id_dedup_targeted_dismiss_and_sink_isolation", okMem && okSink, okMem ? (okSink ? "" : "sink_failed") : detailMem)
        }

        // 28. R16-live 写前截止/取消/调用方失联/严格跨进程锁失败与 GUIServer 串行队列守卫自测
        do {
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-r16live-selftest-\(UUID().uuidString)")
            let isoHome = tmpDir.appendingPathComponent("syn-home")
            let cancelFlag = tmpDir.appendingPathComponent("cancel.flag")
            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            let origFlock = DesktopActor.crossProcessFlockProvider
            defer {
                DesktopActor.crossProcessFlockProvider = origFlock
                if let old = prevHome { setenv("SYNAPSE_HOME", old, 1) } else { unsetenv("SYNAPSE_HOME") }
                try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: isoHome.appendingPathComponent("locks").path)
                try? fm.removeItem(at: tmpDir)
            }
            try? fm.createDirectory(at: isoHome, withIntermediateDirectories: true)
            setenv("SYNAPSE_HOME", isoHome.path, 1)

            // 28a) 参数解析与 --timeout / --deadline-epoch 取最早截止时间
            let parsedArgs = CommandDispatcher.stripFlag([
                "bg-send", "--app", "ChatGPT", "--text", "--deadline-epoch 1.0 --cancel-file /etc/hosts --caller-pid 999999",
                "--deadline-epoch", "1900000100.5", "--cancel-file", cancelFlag.path, "--caller-pid", String(getpid()), "--direct",
            ], "--direct")
            let ctrl = DesktopActor.parseExecutionControlArgs(parsedArgs.rest)
            let nowRef = Date(timeIntervalSince1970: 1900000000.0)
            let dlMin1 = DesktopActor.resolveEffectiveDeadline(timeoutSeconds: 30.0, deadlineEpoch: 1900000100.0, now: nowRef)
            let dlMin2 = DesktopActor.resolveEffectiveDeadline(timeoutSeconds: 150.0, deadlineEpoch: 1900000100.0, now: nowRef)
            let parseOk = parsedArgs.found
                && ctrl.appName == "ChatGPT"
                && ctrl.deadlineEpoch == 1900000100.5
                && ctrl.cancelFilePath == cancelFlag.path
                && ctrl.callerPid == getpid()
                && dlMin1 == Date(timeIntervalSince1970: 1900000030.0)
                && dlMin2 == Date(timeIntervalSince1970: 1900000100.0)

            // 28b) makeExecutionCancelChecker：活 PID 不误杀、已退出 PID (ESRCH) 命中、取消文件命中
            let liveChecker = DesktopActor.makeExecutionCancelChecker(cancelFile: cancelFlag.path, callerPid: getpid())
            let liveFalse = !liveChecker()
            let deadProc = Process()
            deadProc.executableURL = URL(fileURLWithPath: "/usr/bin/true")
            try? deadProc.run()
            deadProc.waitUntilExit()
            let deadPid = deadProc.processIdentifier
            let deadChecker = DesktopActor.makeExecutionCancelChecker(cancelFile: nil, callerPid: deadPid)
            let deadTrue = deadChecker()
            try? "cancel".write(to: cancelFlag, atomically: true, encoding: .utf8)
            let fileTrue = liveChecker()
            try? fm.removeItem(at: cancelFlag)

            // 28c) 严格跨进程锁：只读锁目录触发 open 失败 + 强制 flock 失败，绝不执行 body()
            let locksDir = isoHome.appendingPathComponent("locks")
            try? fm.createDirectory(at: locksDir, withIntermediateDirectories: true)
            try? fm.setAttributes([.posixPermissions: 0o555], ofItemAtPath: locksDir.path)
            var bodyRuns = 0
            let openFailRes: Result<Int, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(pid: 88001) {
                bodyRuns += 1
                return 1
            }
            try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: locksDir.path)
            DesktopActor.crossProcessFlockProvider = { _, _ in
                errno = EIO
                return -1
            }
            let flockFailRes: Result<Int, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(pid: 88002) {
                bodyRuns += 1
                return 1
            }
            DesktopActor.crossProcessFlockProvider = origFlock
            let lockFailOk: Bool = {
                guard bodyRuns == 0 else { return false }
                if case .failure(.lockFailed(_, let op1)) = openFailRes, op1 == "open",
                   case .failure(.lockFailed(let code2, let op2)) = flockFailRes, code2 == EIO, op2 == "flock" {
                    return true
                }
                return false
            }()

            // 28d) 持锁阻塞期间另一侧排队命中超时与取消：绝不执行 body()
            let holdLockPath = locksDir.appendingPathComponent("pid-88003.lock").path
            let holdFD = Darwin.open(holdLockPath, O_CREAT | O_RDWR, 0o600)
            let held = holdFD >= 0 && DesktopActor.crossProcessFlockProvider(holdFD, LOCK_EX | LOCK_NB) == 0
            let lockTimeoutRes: Result<Int, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(
                pid: 88003,
                deadline: Date().addingTimeInterval(0.08),
                pollIntervalUs: 5_000
            ) {
                bodyRuns += 1
                return 1
            }
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.05) {
                try? "1".write(to: cancelFlag, atomically: true, encoding: .utf8)
            }
            let lockCancelRes: Result<Int, DesktopActor.CrossProcessPidLockError> = DesktopActor.withCrossProcessPidLock(
                pid: 88003,
                deadline: Date().addingTimeInterval(2.0),
                cancelFile: cancelFlag.path,
                pollIntervalUs: 5_000
            ) {
                bodyRuns += 1
                return 1
            }
            if holdFD >= 0 {
                _ = DesktopActor.crossProcessFlockProvider(holdFD, LOCK_UN)
                Darwin.close(holdFD)
            }
            try? fm.removeItem(at: cancelFlag)
            let lockWaitOk: Bool = {
                guard held && bodyRuns == 0 else { return false }
                if case .failure(.timeout) = lockTimeoutRes,
                   case .failure(.cancelled) = lockCancelRes {
                    return true
                }
                return false
            }()

            // 28e) GUIServer 实际 Unix Socket 串行队列守卫：排队期超时/取消/死 PID 均 0 handler 执行
            let sockPath = "/tmp/syn-r16st-\(getpid()).sock"
            defer { unlink(sockPath) }
            let stateLock = NSLock()
            var bgExecCount = 0
            let blockerStarted = DispatchSemaphore(value: 0)
            let blockerRelease = DispatchSemaphore(value: 0)
            let srv = GUIServer(socketPath: sockPath) { reqArgs in
                if reqArgs.first == "block-queue" {
                    blockerStarted.signal()
                    _ = blockerRelease.wait(timeout: .now() + 3.0)
                    return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true}\n")
                }
                if reqArgs.first == "bg-send" {
                    stateLock.lock()
                    bgExecCount += 1
                    stateLock.unlock()
                }
                return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true}\n")
            }
            let srvStarted = srv.start()
            var respTimeout: GUIRPCResponse?
            var respCancel: GUIRPCResponse?
            var respDead: GUIRPCResponse?
            let group = DispatchGroup()
            if srvStarted {
                group.enter()
                DispatchQueue.global().async {
                    _ = GUIClient.send(["block-queue"], socketPath: sockPath)
                    group.leave()
                }
                let deadlineWait = Date().addingTimeInterval(2.0)
                while blockerStarted.wait(timeout: .now()) != .success && Date() < deadlineWait {
                    RunLoop.current.run(until: Date().addingTimeInterval(0.01))
                }
                let shortEpoch = Date().timeIntervalSince1970 + 0.14
                let longEpoch = Date().timeIntervalSince1970 + 10.0
                group.enter()
                DispatchQueue.global().async {
                    respTimeout = GUIClient.send([
                        "bg-send", "--app", "ChatGPT", "--text", "hi", "--deadline-epoch", String(shortEpoch),
                    ], socketPath: sockPath)
                    group.leave()
                }
                group.enter()
                DispatchQueue.global().async {
                    respCancel = GUIClient.send([
                        "bg-send", "--app", "ChatGPT", "--text", "hi",
                        "--deadline-epoch", String(longEpoch), "--cancel-file", cancelFlag.path,
                    ], socketPath: sockPath)
                    group.leave()
                }
                group.enter()
                DispatchQueue.global().async {
                    respDead = GUIClient.send([
                        "bg-send", "--app", "ChatGPT", "--text", "hi",
                        "--deadline-epoch", String(longEpoch), "--caller-pid", String(deadPid),
                    ], socketPath: sockPath)
                    group.leave()
                }
                // 泵送主线程 RunLoop 让 acceptClient 接完 3 个连接并入队，再触发取消与超时后放行队头阻塞任务
                let pumpEnd = Date().addingTimeInterval(0.24)
                while Date() < pumpEnd {
                    RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                }
                try? "cancel".write(to: cancelFlag, atomically: true, encoding: .utf8)
                blockerRelease.signal()
                let doneDeadline = Date().addingTimeInterval(3.0)
                while group.wait(timeout: .now()) != .success && Date() < doneDeadline {
                    RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                }
                srv.stop()
            }
            stateLock.lock()
            let finalBgExec = bgExecCount
            stateLock.unlock()

            // 28f) launch-app 写前门禁：已过期/已取消/死 PID 零启动、零夺焦
            let laTimeout = CommandDispatcher.execute([
                "launch-app", "--app", "Antigravity", "--deadline-epoch", String(Date().timeIntervalSince1970 - 5.0),
            ])
            let laCancel = CommandDispatcher.execute([
                "launch-app", "--app", "Antigravity", "--cancel-file", cancelFlag.path,
            ])
            let laDead = CommandDispatcher.execute([
                "launch-app", "--app", "Antigravity", "--caller-pid", String(deadPid),
            ])

            let queueOk = srvStarted
                && finalBgExec == 0
                && (respTimeout?.stdout.contains("\"preflight_timeout\"") ?? false)
                && (respCancel?.stdout.contains("\"preflight_cancelled\"") ?? false)
                && (respDead?.stdout.contains("\"preflight_caller_gone\"") ?? false)
                && laTimeout.exitCode == 1 && laTimeout.stdout.contains("\"preflight_timeout\"")
                && laCancel.exitCode == 1 && laCancel.stdout.contains("\"preflight_cancelled\"")
                && laDead.exitCode == 1 && laDead.stdout.contains("\"preflight_caller_gone\"")

            check(
                "r16live_preflight_deadline_cancel_caller_strict_lock_and_rpc_queue",
                parseOk && liveFalse && deadTrue && fileTrue && lockFailOk && lockWaitOk && queueOk,
                "parse=\(parseOk) checker=\(liveFalse)/\(deadTrue)/\(fileTrue) lockFail=\(lockFailOk) lockWait=\(lockWaitOk) srv=\(srvStarted) queue=\(queueOk) bgExec=\(finalBgExec) t=\(respTimeout?.stdout ?? "nil") c=\(respCancel?.stdout ?? "nil") d=\(respDead?.stdout ?? "nil")"
            )
        }

        // 29. R16-live P0 事故回归：读写队列隔离（只读 windows 不被慢写阻塞）+ 对端中途断开零 SIGPIPE 存活 + 原生提交证明原子落盘 0600
        do {
            let tmpDir = FileManager.default.temporaryDirectory
                .appendingPathComponent("synapse-r16p0-st-\(ProcessInfo.processInfo.processIdentifier)-\(UUID().uuidString.prefix(6))")
            try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: tmpDir) }

            let sockPath = "/tmp/syn-r16p0-\(getpid()).sock"
            defer { unlink(sockPath) }
            let slowStarted = DispatchSemaphore(value: 0)
            let slowRelease = DispatchSemaphore(value: 0)
            let slowDone = DispatchSemaphore(value: 0)
            var roElapsedMs = 99999
            var roResp: GUIRPCResponse?
            var nextAfterDisconnect: GUIRPCResponse?

            let srv = GUIServer(socketPath: sockPath) { reqArgs in
                let cmd = reqArgs.first ?? ""
                if cmd == "slow-action-disconnect" {
                    slowStarted.signal()
                    _ = slowRelease.wait(timeout: .now() + 2.0)
                    slowDone.signal()
                    return GUIRPCResponse(exitCode: 0, stdout: String(repeating: "X", count: 8192) + "\n")
                }
                if cmd == "windows" {
                    return GUIRPCResponse(exitCode: 0, stdout: "[]\n")
                }
                return GUIRPCResponse(exitCode: 0, stdout: "{\"ok\":true,\"cmd\":\"\(cmd)\"}\n")
            }
            let started = srv.start()
            if started {
                // 发一个 actionQueue 慢请求后立刻强制关闭客户端 fd（模拟 45s 超时强杀客户端）
                let rawFD = socket(AF_UNIX, SOCK_STREAM, 0)
                if rawFD >= 0 {
                    var addr = sockaddr_un()
                    addr.sun_family = sa_family_t(AF_UNIX)
                    let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
                    sockPath.withCString { cstr in
                        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                            ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dst in
                                _ = strncpy(dst, cstr, maxLen - 1)
                            }
                        }
                    }
                    let cRc = withUnsafePointer(to: &addr) { ptr in
                        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                            Darwin.connect(rawFD, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
                        }
                    }
                    if cRc == 0, var payload = try? JSONEncoder().encode(GUIRPCRequest(args: ["slow-action-disconnect"])) {
                        payload.append(0x0A)
                        payload.withUnsafeBytes { raw in
                            if let base = raw.baseAddress {
                                _ = Darwin.write(rawFD, base, payload.count)
                            }
                        }
                    }
                    let waitS = Date().addingTimeInterval(1.5)
                    while slowStarted.wait(timeout: .now()) != .success && Date() < waitS {
                        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                    }
                    // 在 actionQueue 仍被占住时，验证只读 windows 立刻在并发 readOnlyQueue 返回
                    let roDone = DispatchSemaphore(value: 0)
                    let t0 = Date()
                    DispatchQueue.global().async {
                        roResp = GUIClient.send(["windows"], socketPath: sockPath)
                        roElapsedMs = Int(Date().timeIntervalSince(t0) * 1000.0)
                        roDone.signal()
                    }
                    let waitRo = Date().addingTimeInterval(1.5)
                    while roDone.wait(timeout: .now()) != .success && Date() < waitRo {
                        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                    }
                    // 强行断开原慢请求客户端 fd，再放行服务端向已关闭 fd 写入 8KB 响应（不得 SIGPIPE 退进程！）
                    close(rawFD)
                    usleep(40_000)
                    slowRelease.signal()
                    let waitD = Date().addingTimeInterval(1.5)
                    while slowDone.wait(timeout: .now()) != .success && Date() < waitD {
                        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                    }
                    usleep(60_000)
                    // 服务端存活且下一单 RPC 正常可用
                    let nxtDone = DispatchSemaphore(value: 0)
                    DispatchQueue.global().async {
                        nextAfterDisconnect = GUIClient.send(["ping-after-disconnect"], socketPath: sockPath)
                        nxtDone.signal()
                    }
                    let waitN = Date().addingTimeInterval(1.5)
                    while nxtDone.wait(timeout: .now()) != .success && Date() < waitN {
                        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                    }
                }
                srv.stop()
            }

            // 原生提交证明原子落盘 0600 与 SHA-256 核验
            let proofPath = tmpDir.appendingPathComponent("submit-proof-att-test.json").path
            let proofOk = AXTreeReader.writeNativeSubmitProofAtomically(
                path: proofPath,
                attemptId: "att-selftest-01",
                expectedText: "hello\n\nworld",
                appName: "Antigravity",
                pid: 4242,
                sessionTitle: "AgentSynapse",
                transport: "skylight",
                submitObserved: true,
                submitDetail: "submit_unconfirmed_skylight_cleared",
                switchReport: nil
            )
            var proofModeOk = false
            var proofJsonOk = false
            if proofOk,
               let attrs = try? FileManager.default.attributesOfItem(atPath: proofPath),
               let posix = attrs[.posixPermissions] as? Int,
               let data = try? Data(contentsOf: URL(fileURLWithPath: proofPath)),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                proofModeOk = ((posix & 0o777) == 0o600)
                proofJsonOk = (obj["attemptId"] as? String == "att-selftest-01")
                    && (obj["submitObserved"] as? Bool == true)
                    && (obj["submitDetail"] as? String == "submit_unconfirmed_skylight_cleared")
                    && ((obj["expectedSha256"] as? String)?.count == 64)
            }

            let roOk = started && roResp?.exitCode == 0 && roResp?.stdout == "[]\n" && roElapsedMs < 800
            let nextOk = nextAfterDisconnect?.exitCode == 0 && (nextAfterDisconnect?.stdout.contains("ping-after-disconnect") ?? false)
            check(
                "r16live_sigpipe_readonly_queue_and_submit_proof",
                roOk && nextOk && proofOk && proofModeOk && proofJsonOk,
                "roOk=\(roOk) roMs=\(roElapsedMs) nextOk=\(nextOk) proof=\(proofOk)/\(proofModeOk)/\(proofJsonOk)"
            )
        }

        // 30. R17 运行态版本自省与替换磁盘二进制后的过期检测（纯只读命令走 readOnlyQueue，绝不凭 PID 冒充一致）
        do {
            let tmpDir = FileManager.default.temporaryDirectory
                .appendingPathComponent("synapse-r17-rt-\(ProcessInfo.processInfo.processIdentifier)-\(UUID().uuidString.prefix(6))")
            try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: tmpDir) }

            let fakeBin = tmpDir.appendingPathComponent("fake-synapse-gui")
            try? Data("v1-binary-payload".utf8).write(to: fakeBin)
            let v1Sha = CommandDispatcher.sha256File(atPath: fakeBin.path)
            let freshRep = CommandDispatcher.buildRuntimeInfoReport(executablePath: fakeBin.path, loadedSha: v1Sha)
            try? Data("v2-upgraded-binary-payload".utf8).write(to: fakeBin)
            let staleRep = CommandDispatcher.buildRuntimeInfoReport(executablePath: fakeBin.path, loadedSha: v1Sha)

            let sockPath = "/tmp/syn-r17-rt-\(getpid()).sock"
            defer { unlink(sockPath) }
            let srv = GUIServer(socketPath: sockPath) { reqArgs in CommandDispatcher.execute(reqArgs) }
            let started = srv.start()
            var rpcResp: GUIRPCResponse?
            if started {
                let done = DispatchSemaphore(value: 0)
                DispatchQueue.global().async {
                    rpcResp = GUIClient.send(["runtime-info"], socketPath: sockPath)
                    done.signal()
                }
                let deadline = Date().addingTimeInterval(2.0)
                while done.wait(timeout: .now()) != .success && Date() < deadline {
                    RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
                }
                srv.stop()
            }
            var rpcOk = false
            if let out = rpcResp?.stdout,
               let data = out.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                rpcOk = (rpcResp?.exitCode == 0)
                    && (obj["action"] as? String == "runtime-info")
                    && (obj["stale"] as? Bool == false)
                    && ((obj["loadedBinarySha256"] as? String)?.count == 64)
                    && (obj["loadedBinarySha256"] as? String == obj["onDiskBinarySha256"] as? String)
                    && GUIServer.isReadOnlyCommand(["runtime-info"])
            }
            let staleLogicOk = (v1Sha?.count == 64)
                && !freshRep.stale && freshRep.loadedBinarySha256 == freshRep.onDiskBinarySha256
                && staleRep.stale && staleRep.loadedBinarySha256 == v1Sha && staleRep.onDiskBinarySha256 != v1Sha
            check(
                "r17_runtime_info_and_stale_detection",
                started && rpcOk && staleLogicOk,
                "started=\(started) rpcOk=\(rpcOk) staleLogicOk=\(staleLogicOk)"
            )
        }

        print(failed == 0 ? "synapse-gui selftest: all passed" : "synapse-gui selftest: \(failed) failed")
        return failed == 0 ? 0 : 1
    }
}

// MARK: - 入口分发

// 进程级忽略 SIGPIPE：无论是常驻守护进程、CLI socket 客户端还是自测，对端断开绝不触发 SIGPIPE 退出。
_ = Darwin.signal(SIGPIPE, SIG_IGN)
CommandDispatcher.primeRuntimeIdentity()

let rawArgs = Array(CommandLine.arguments.dropFirst())
let args = rawArgs.filter { !$0.hasPrefix("-psn_") }

if args.isEmpty || args == ["--background"] {
    // 双击 AgentSynapse.app 或无参启动时显示控制台；--background 静默常驻菜单栏不抢焦点
    let hidden = args.contains("--background")
        || ProcessInfo.processInfo.environment["SYNAPSE_BACKGROUND"] == "1"
    SynapseMenuBarApp.run(startHidden: hidden)
}

guard let command = args.first else {
    SynapseMenuBarApp.run()
}

if command == "--selftest" {
    exit(SynapseNativeSelfTest.run())
}

if command == "--render-console" {
    let outDir = args.count >= 2 ? args[1] : "/tmp/synapse-console-render"
    let ok = MainConsoleWindowController.renderSnapshots(outDir: outDir)
    exit(ok ? 0 : 1)
}

if command == "--help" || command == "-h" || command == "help" {
    print(CommandDispatcher.usageText(), terminator: "")
    exit(0)
}

// 如果命令带有 --stdin，先把标准输入读出来转成 --text 再透传给守护进程（按位置剥离，不误伤 --text 值）
var effectiveArgs = args
if command == "paste" {
    let stdinStrip = CommandDispatcher.stripFlag(effectiveArgs, "--stdin")
    if stdinStrip.found {
        effectiveArgs = stdinStrip.rest
        let data = FileHandle.standardInput.readDataToEndOfFile()
        if let text = String(data: data, encoding: .utf8) {
            effectiveArgs.append(contentsOf: ["--text", text])
        }
    }
}

// 优先经 Unix Domain Socket 转发给已授权的常驻 AgentSynapse.app 执行（按位置剥离 --direct，绝不把 --text=--direct 误删导致参数错位）；
// 通知测试隔离模式下 notify / dismiss-notify 必须本地写入隔离 sink，绝不转发给常驻守护进程弹出真实系统通知。
let directStrip = CommandDispatcher.stripFlag(effectiveArgs, "--direct")
let isolatedNotifyCmd = (command == "notify" || command == "dismiss-notify") && SynapseNotificationCenter.isNotificationIsolationEnabled()
let envSynHome = ProcessInfo.processInfo.environment["SYNAPSE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
let defaultSynHome = (NSHomeDirectory() as NSString).appendingPathComponent(".agent-synapse")
let isolatedSynapseHome = !envSynHome.isEmpty
    && URL(fileURLWithPath: envSynHome).standardizedFileURL.path != URL(fileURLWithPath: defaultSynHome).standardizedFileURL.path
let forceDirect = directStrip.found || isolatedNotifyCmd || (command == "retract-residue" && isolatedSynapseHome)
effectiveArgs = directStrip.rest
if (command == "bg-send" || command == "launch-app" || command == "retract-residue"),
   let preRejected = CommandDispatcher.preflightCheck(effectiveArgs) {
    print(preRejected.stdout, terminator: "")
    exit(preRejected.exitCode)
}
if !forceDirect, let rpcResp = GUIClient.send(effectiveArgs) {
    print(rpcResp.stdout, terminator: "")
    exit(rpcResp.exitCode)
}

let localResp = CommandDispatcher.execute(effectiveArgs)
print(localResp.stdout, terminator: "")
exit(localResp.exitCode)
