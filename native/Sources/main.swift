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

        case "tasks-titles":
            let doRefresh = hasFlag(args, "--refresh")
            if doRefresh {
                DispatchTaskSummary.invalidateSessionMetaCache()
            }
            let items = DispatchTaskSummary.loadRecent(limit: 200)
            let rows: [[String: Any]] = items.map { t in
                [
                    "taskPrefix": String(t.task.prefix(8)),
                    "targetAgent": t.targetAgent,
                    "shortTargetSession": t.shortTargetSession,
                    "sessionTitle": t.sessionTitle ?? "",
                    "displayTargetTitle": t.displayTargetSessionTitle,
                    "callerAgent": t.callerAgent,
                    "shortCallerSession": t.shortCallerSession,
                    "callerTitle": t.callerTitle ?? "",
                    "displayCallerTitle": t.displayCallerSessionTitle,
                    "isArchived": t.isArchived,
                    "synapseArchived": t.isSynapseArchived,
                    "recoveryState": t.recoveryState ?? "",
                    "recoveryReason": t.recoveryReason ?? "",
                    "recoveryAction": t.recoveryAction ?? "",
                    "workerActive": t.workerActive,
                ]
            }
            let payload: [String: Any] = [
                "pid": ProcessInfo.processInfo.processIdentifier,
                "refreshed": doRefresh,
                "count": rows.count,
                "tasks": rows,
            ]
            let jsonText: String
            if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]),
               let s = String(data: data, encoding: .utf8) {
                jsonText = s + "\n"
            } else {
                jsonText = "{}\n"
            }
            return GUIRPCResponse(exitCode: 0, stdout: jsonText)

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

        // 11. 菜单栏小图标方向防倒置回归：栅格化为 36×36 (@2x) 位图，验证上方居中 1 个节点、下方左右 2 个节点（底边水平）
        do {
            let img = SynapseMenuBarIcon.makeTemplateImage(ready: true)
            let w = 36, h = 36
            var okOrientation = false
            if let rep = NSBitmapImageRep(
                bitmapDataPlanes: nil, pixelsWide: w, pixelsHigh: h,
                bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0
            ) {
                rep.size = NSSize(width: 18, height: 18)
                NSGraphicsContext.saveGraphicsState()
                NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
                img.draw(in: NSRect(x: 0, y: 0, width: 18, height: 18))
                NSGraphicsContext.restoreGraphicsState()

                // NSBitmapImageRep colorAt(x, y): y=0 为顶部，y=35 为底部
                func inkCount(xRange: Range<Int>, yRange: Range<Int>) -> Int {
                    var cnt = 0
                    for py in yRange {
                        for px in xRange {
                            if let c = rep.colorAt(x: px, y: py), c.alphaComponent > 0.25 {
                                cnt += 1
                            }
                        }
                    }
                    return cnt
                }
                let topCenter = inkCount(xRange: 13..<23, yRange: 2..<14)
                let topLeft = inkCount(xRange: 2..<12, yRange: 2..<14)
                let topRight = inkCount(xRange: 24..<34, yRange: 2..<14)
                let bottomLeft = inkCount(xRange: 2..<14, yRange: 20..<34)
                let bottomRight = inkCount(xRange: 22..<34, yRange: 20..<34)
                let bottomCenter = inkCount(xRange: 15..<21, yRange: 29..<35)
                // 正三角：上方仅中间有节点（左右角落空白），下方左右对称有双节点且底部居中空白
                okOrientation = img.isTemplate
                    && topCenter >= 15 && topLeft == 0 && topRight == 0
                    && bottomLeft >= 15 && bottomRight >= 15
                    && abs(bottomLeft - bottomRight) <= 4
                    && bottomCenter == 0
            }
            check("menubar_icon_upright_triangle", okOrientation)
        }

        // 12. 监控台剪贴板文件名过滤与投递/实收状态区分自测
        do {
            let clipFiltered = DispatchTaskSummary.sanitizeSingleLineTitle("codex-clipboard-ee000007-0000-4000-8000-000000000c3d.png")
            let normalTitle = DispatchTaskSummary.sanitizeSingleLineTitle("# 正常会话标题")
            let notifiedLabel = L10n.statusLabel("notified", lang: .zh)
            let queuedLabel = L10n.statusLabel("queued", lang: .zh)
            let noFlashLabel = L10n.statusLabel("deferred_no_flash", lang: .zh)
            check("task_monitor_title_and_status_classification",
                  clipFiltered == nil && normalTitle == "正常会话标题"
                  && notifiedLabel == "仅系统通知" && queuedLabel == "已入队" && noFlashLabel == "已禁切窗·待重试")
        }

        // 13. 任务工作摘要脱敏提取、旧锚点 SHA-256 归属校验与隔离恢复自测
        do {
            let exTitle = TaskSummaryExtractor.extract(rawText: "原始长正文", explicitTitle: "修复反重力提前回传（token=sk-1234567890abcdef1234）")
            let exSecretOnly = TaskSummaryExtractor.extract(rawText: "api_key=sk-1234567890abcdef1234 ghp_abcdefghijklmnopqrstuvwxyz123456")
            let exPathRedacted = TaskSummaryExtractor.extract(
                rawText: "[synapse:ee100006000000000000000000000000]\n\n给任务监控台每条记录加工作摘要。先完成原P0，再执行 tmp/synapse-3b1d541/r6b/subtitle/task.md，含安装重启。",
                sessionTitle: "AgentSynapse"
            )
            // 隔离环境验证旧记录只读锚点恢复（校验 SHA-256 匹配才显示，篡改哈希必须拒显）
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-sum-selftest-\(UUID().uuidString)")
            let sHome = tmpDir.appendingPathComponent("synapse")
            let brain = tmpDir.appendingPathComponent("brain")
            let sess = "sess-st-01"
            let tpath = brain.appendingPathComponent(sess).appendingPathComponent(".system_generated/logs/transcript_full.jsonl")
            let dOk = sHome.appendingPathComponent("dispatches/11111111111111111111111111111111")
            let dBad = sHome.appendingPathComponent("dispatches/22222222222222222222222222222222")
            try? fm.createDirectory(at: tpath.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? fm.createDirectory(at: dOk, withIntermediateDirectories: true)
            try? fm.createDirectory(at: dBad, withIntermediateDirectories: true)
            let marker = "[synapse:11111111111111111111111111111111]\n\n"
            let fullMsg = marker + "给任务监控台增加工作摘要，参考 /Users/demo/secret.txt"
            let sha = TaskSummaryExtractor.sha256Hex(fullMsg)
            let rowObj: [String: Any] = [
                "step_index": 42, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                "content": "<USER_REQUEST>\n\(fullMsg)\n</USER_REQUEST>",
            ]
            if let rowData = try? JSONSerialization.data(withJSONObject: rowObj),
               let rowStr = String(data: rowData, encoding: .utf8) {
                try? (rowStr + "\n").write(to: tpath, atomically: true, encoding: .utf8)
            }
            let taskOkObj: [String: Any] = [
                "task": "11111111111111111111111111111111", "callerAgent": "codex", "callerSession": "c1",
                "targetAgent": "agy", "targetSession": sess, "status": "done", "updatedAt": 1798628000,
                "marker": marker, "sha256": sha,
                "binding": ["anchor": 42, "transcript": tpath.path],
            ]
            let taskBadObj: [String: Any] = [
                "task": "22222222222222222222222222222222", "callerAgent": "codex", "callerSession": "c1",
                "targetAgent": "agy", "targetSession": sess, "status": "done", "updatedAt": 1798627999,
                "marker": marker, "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
                "binding": ["anchor": 42, "transcript": tpath.path],
            ]
            if let d1 = try? JSONSerialization.data(withJSONObject: taskOkObj) {
                try? d1.write(to: dOk.appendingPathComponent("task.json"))
            }
            if let d2 = try? JSONSerialization.data(withJSONObject: taskBadObj) {
                try? d2.write(to: dBad.appendingPathComponent("task.json"))
            }
            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            let prevBrain = getenv("AGY_BRAIN_DIR").map { String(cString: $0) }
            setenv("SYNAPSE_HOME", sHome.path, 1)
            setenv("AGY_BRAIN_DIR", brain.path, 1)
            DispatchTaskSummary.invalidateSessionMetaCache()
            let loaded = DispatchTaskSummary.loadRecent(limit: 10)
            if let ph = prevHome { setenv("SYNAPSE_HOME", ph, 1) } else { unsetenv("SYNAPSE_HOME") }
            if let pb = prevBrain { setenv("AGY_BRAIN_DIR", pb, 1) } else { unsetenv("AGY_BRAIN_DIR") }
            DispatchTaskSummary.invalidateSessionMetaCache()
            try? fm.removeItem(at: tmpDir)

            let okItem = loaded.first { $0.task == "11111111111111111111111111111111" }
            let badItem = loaded.first { $0.task == "22222222222222222222222222222222" }
            let okSummary = okItem?.workSummary ?? ""
            check("task_monitor_work_summary_extraction_and_anchor_recovery",
                  exTitle?.display == "修复反重力提前回传"
                  && exSecretOnly == nil
                  && exPathRedacted?.display == "给任务监控台每条记录加工作摘要"
                  && okSummary.contains("给任务监控台增加工作摘要")
                  && !okSummary.contains("/Users/")
                  && badItem?.workSummary == nil)
        }

        // 14. R7 跨适配器旧摘要恢复（Claude binding.jsonl 数组 + Codex input_text 换行 + 错会话拒显）+ 补漏脱敏 + 53 字长显式标题 + 680/820/920 中英文零重叠自测
        do {
            // 14a) 补漏脱敏：邮箱紧接中文、带国家码括号北美电话、相对源码路径；不误伤版本号和普通中文
            let exEmailCn = TaskSummaryExtractor.extract(rawText: "联系 foo@bar.com请查收并修复 src/module/file.swift 与版本号 v2.5.1（2026-12-30）")
            let exUsPhone = TaskSummaryExtractor.extract(rawText: "紧急联系 +1 (415) 555-0199 或 (415) 555-0199 处理订单接口超时")
            let redactionOk = (exEmailCn?.full.contains("foo@bar.com") == false)
                && (exEmailCn?.full.contains("src/module/file.swift") == false)
                && (exEmailCn?.full.contains("v2.5.1") == true)
                && (exEmailCn?.full.contains("2026-12-30") == true)
                && (exUsPhone?.full.contains("415") == false)
                && (exUsPhone?.full.contains("555-0199") == false)
                && (exUsPhone?.full.contains("处理订单接口超时") == true)

            // 14b) 隔离验证 Claude (binding.jsonl 数组 content) + Codex (input_text "\n" 拼接 + state_5.sqlite) + AGY 错会话拒显 + 53 字长显式标题
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-r7-selftest-\(UUID().uuidString)")
            let sHome = tmpDir.appendingPathComponent("synapse")
            let clProjects = tmpDir.appendingPathComponent("claude-proj")
            let cxHome = tmpDir.appendingPathComponent("codex-home")
            let brain = tmpDir.appendingPathComponent("brain")
            let clFile = clProjects.appendingPathComponent("p1/cl-sess-1.jsonl")
            let cxFile = cxHome.appendingPathComponent("sessions/rollout-cx.jsonl")
            let cxOther = cxHome.appendingPathComponent("sessions/rollout-other.jsonl")
            let agyOther = brain.appendingPathComponent("other-sess/.system_generated/logs/transcript_full.jsonl")
            for u in [clFile, cxFile, cxOther, agyOther] {
                try? fm.createDirectory(at: u.deletingLastPathComponent(), withIntermediateDirectories: true)
            }

            // Claude: array content [{"type":"text","text":...}, {"type":"text","text":...}]
            let clMarker = "[synapse:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]\n\n"
            let clPart1 = clMarker + "排查网关超时根因"
            let clPart2 = "补充连接池压测报告"
            let clFull = clPart1 + "\n" + clPart2
            let clRow: [String: Any] = [
                "type": "user",
                "message": [
                    "role": "user",
                    "content": [
                        ["type": "text", "text": clPart1],
                        ["type": "text", "text": clPart2],
                    ],
                ],
            ]
            if let d = try? JSONSerialization.data(withJSONObject: clRow), let s = String(data: d, encoding: .utf8) {
                try? (s + "\n").write(to: clFile, atomically: true, encoding: .utf8)
            }

            // Codex: response_item input_text joined with "\n", ignoring non-input_text block
            let cxMarker = "[synapse:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb]\n\n"
            let cxP1 = cxMarker + "重构订单对账任务"
            let cxP2 = "补齐幂等性单测"
            let cxFull = cxP1 + "\n" + cxP2
            let cxRow: [String: Any] = [
                "type": "response_item",
                "payload": [
                    "type": "message",
                    "role": "user",
                    "content": [
                        ["type": "input_text", "text": cxP1],
                        ["type": "output_text", "text": "SHOULD_BE_IGNORED"],
                        ["type": "input_text", "text": cxP2],
                    ],
                ],
            ]
            if let d = try? JSONSerialization.data(withJSONObject: cxRow), let s = String(data: d, encoding: .utf8) {
                try? (s + "\n").write(to: cxFile, atomically: true, encoding: .utf8)
                try? (s + "\n").write(to: cxOther, atomically: true, encoding: .utf8)
            }
            // Write Codex state_5.sqlite pointing cx-uuid to cxFile (so pointing to cxOther fails ownership!)
            let cxUuid = "019c0000-0000-7000-8000-000000000077"
            var db: OpaquePointer?
            let dbPath = cxHome.appendingPathComponent("state_5.sqlite").path
            if sqlite3_open(dbPath, &db) == SQLITE_OK {
                sqlite3_exec(db, "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT, archived INTEGER, cwd TEXT);", nil, nil, nil)
                let ins = "INSERT INTO threads VALUES ('\(cxUuid)', '\(cxFile.path)', 'Codex R7', 0, '/tmp');"
                sqlite3_exec(db, ins, nil, nil, nil)
                sqlite3_close(db)
            }

            // AGY other session transcript (must be rejected when targetSession != other-sess)
            let agyMarker = "[synapse:cccccccccccccccccccccccccccccccc]\n\n"
            let agyFull = agyMarker + "不应该被错会话恢复的文本"
            let agyRow: [String: Any] = [
                "step_index": 5, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                "content": "<USER_REQUEST>\n\(agyFull)\n</USER_REQUEST>",
            ]
            if let d = try? JSONSerialization.data(withJSONObject: agyRow), let s = String(data: d, encoding: .utf8) {
                try? (s + "\n").write(to: agyOther, atomically: true, encoding: .utf8)
            }

            func writeTask(_ id: String, _ obj: [String: Any]) {
                let dir = sHome.appendingPathComponent("dispatches/\(id)")
                try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
                if let d = try? JSONSerialization.data(withJSONObject: obj) {
                    try? d.write(to: dir.appendingPathComponent("task.json"))
                }
            }
            // Claude valid (binding.jsonl)
            writeTask("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", [
                "task": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "callerAgent": "agy", "callerSession": "s0",
                "targetAgent": "claude", "targetSession": "cl-sess-1", "status": "done", "updatedAt": 1798629005,
                "marker": clMarker, "sha256": TaskSummaryExtractor.sha256Hex(clFull),
                "binding": ["anchor": 1, "jsonl": clFile.path],
            ])
            // Codex valid
            writeTask("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", [
                "task": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "callerAgent": "agy", "callerSession": "s0",
                "targetAgent": "codex", "targetSession": cxUuid, "status": "done", "updatedAt": 1798629004,
                "marker": cxMarker, "sha256": TaskSummaryExtractor.sha256Hex(cxFull),
                "binding": ["anchor": 1, "rollout": cxFile.path],
            ])
            // Codex wrong-session rollout spoof -> must reject (nil)
            writeTask("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbb99", [
                "task": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbb99", "callerAgent": "agy", "callerSession": "s0",
                "targetAgent": "codex", "targetSession": cxUuid, "status": "done", "updatedAt": 1798629003,
                "marker": cxMarker, "sha256": TaskSummaryExtractor.sha256Hex(cxFull),
                "binding": ["anchor": 1, "rollout": cxOther.path],
            ])
            // AGY wrong-session transcript spoof -> must reject (nil)
            writeTask("cccccccccccccccccccccccccccccccc", [
                "task": "cccccccccccccccccccccccccccccccc", "callerAgent": "codex", "callerSession": cxUuid,
                "targetAgent": "agy", "targetSession": "target-sess-x", "status": "done", "updatedAt": 1798629002,
                "marker": agyMarker, "sha256": TaskSummaryExtractor.sha256Hex(agyFull),
                "binding": ["anchor": 5, "transcript": agyOther.path],
            ])
            // 53-char explicit title (full retained in title/summaryFull while display truncated)
            let longTitle53 = "修复反重力与跨宿主共享输入框并发误投并补齐全部历史旧记录脱敏恢复和双环境隔离回归验收与尾部检索关键字验证完"
            writeTask("dddddddddddddddddddddddddddddddd", [
                "task": "dddddddddddddddddddddddddddddddd", "callerAgent": "codex", "callerSession": cxUuid,
                "targetAgent": "agy", "targetSession": "target-sess-x", "status": "done", "updatedAt": 1798629006,
                "title": longTitle53, "summary": String(longTitle53.prefix(37)) + "…", "summaryFull": longTitle53,
            ])

            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            let prevCl = getenv("CLAUDE_PROJECTS_DIR").map { String(cString: $0) }
            let prevCx = getenv("CODEX_HOME").map { String(cString: $0) }
            let prevBrain = getenv("AGY_BRAIN_DIR").map { String(cString: $0) }
            setenv("SYNAPSE_HOME", sHome.path, 1)
            setenv("CLAUDE_PROJECTS_DIR", clProjects.path, 1)
            setenv("CODEX_HOME", cxHome.path, 1)
            setenv("AGY_BRAIN_DIR", brain.path, 1)
            DispatchTaskSummary.invalidateSessionMetaCache()
            let loaded = DispatchTaskSummary.loadRecent(limit: 20)
            if let v = prevHome { setenv("SYNAPSE_HOME", v, 1) } else { unsetenv("SYNAPSE_HOME") }
            if let v = prevCl { setenv("CLAUDE_PROJECTS_DIR", v, 1) } else { unsetenv("CLAUDE_PROJECTS_DIR") }
            if let v = prevCx { setenv("CODEX_HOME", v, 1) } else { unsetenv("CODEX_HOME") }
            if let v = prevBrain { setenv("AGY_BRAIN_DIR", v, 1) } else { unsetenv("AGY_BRAIN_DIR") }
            DispatchTaskSummary.invalidateSessionMetaCache()
            try? fm.removeItem(at: tmpDir)

            let clLoaded = loaded.first { $0.task == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }
            let cxLoaded = loaded.first { $0.task == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" }
            let cxWrong = loaded.first { $0.task == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbb99" }
            let agyWrong = loaded.first { $0.task == "cccccccccccccccccccccccccccccccc" }
            let longLoaded = loaded.first { $0.task == "dddddddddddddddddddddddddddddddd" }
            let layoutCheck = MainConsoleWindowController.verifyTasksLayoutNoOverlap()
            let okR7 = redactionOk
                && (clLoaded?.workSummary?.contains("排查网关超时根因") == true)
                && (cxLoaded?.workSummary?.contains("重构订单对账任务") == true)
                && (cxLoaded?.workSummaryFull?.contains("SHOULD_BE_IGNORED") == false)
                && (cxWrong?.workSummary == nil)
                && (agyWrong?.workSummary == nil)
                && (longTitle53.count == 53)
                && (longLoaded?.workSummary?.hasSuffix("…") == true)
                && (longLoaded?.workSummaryFull == longTitle53)
                && (longLoaded?.workSummaryFull?.contains("尾部检索关键字验证完") == true)
                && layoutCheck.ok
            if !okR7 {
                print("r7_detail: redaction=\(redactionOk) cl=\(clLoaded?.workSummary ?? "nil") cx=\(cxLoaded?.workSummary ?? "nil") cxWrong=\(cxWrong?.workSummary ?? "nil") agyWrong=\(agyWrong?.workSummary ?? "nil") len=\(longTitle53.count) longFull=\(longLoaded?.workSummaryFull ?? "nil") layout=\(layoutCheck.detail)")
            }
            check("task_monitor_r7_cross_adapter_redaction_long_title_and_header_layout", okR7)
        }

        // 15) R7 第六项：监控台会话名称精确映射（AGY WAL/繁忙保留/重命名、Codex session_index.jsonl 优先不读 threads.title、OpenCode、未命名防泄露）
        do {
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-title-r7-\(UUID().uuidString)")
            let sHome = tmpDir.appendingPathComponent(".agent-synapse")
            let cxHome = tmpDir.appendingPathComponent(".codex")
            let agyRoot = tmpDir.appendingPathComponent(".gemini/antigravity")
            let brain = agyRoot.appendingPathComponent("brain")
            let ocDbUrl = tmpDir.appendingPathComponent("opencode.db")
            let agId = "11111111-1111-4111-8111-111111111111"
            let agUnnamed = "22222222-2222-4222-8222-222222222222"
            let cxId = "33333333-3333-7333-8333-333333333333"
            let ocId = "sess_opencode_r7_001"
            try? fm.createDirectory(at: sHome.appendingPathComponent("dispatches"), withIntermediateDirectories: true)
            try? fm.createDirectory(at: cxHome, withIntermediateDirectories: true)
            try? fm.createDirectory(at: brain.appendingPathComponent("\(agId)/.system_generated/logs"), withIntermediateDirectories: true)
            try? fm.createDirectory(at: brain.appendingPathComponent("\(agUnnamed)/.system_generated/logs"), withIntermediateDirectories: true)

            // 写入可能被旧实现泄露的 transcript.jsonl
            let leakRow = "{\"type\":\"USER_INPUT\",\"source\":\"USER_EXPLICIT\",\"status\":\"DONE\",\"content\":\"<USER_REQUEST>RAW-AGENT-INSTRUCTION</USER_REQUEST>\"}\n"
            try? leakRow.write(to: brain.appendingPathComponent("\(agId)/.system_generated/logs/transcript.jsonl"), atomically: true, encoding: .utf8)
            try? leakRow.write(to: brain.appendingPathComponent("\(agUnnamed)/.system_generated/logs/transcript.jsonl"), atomically: true, encoding: .utf8)

            // AGY conversation_summaries.db
            let agDbPath = agyRoot.appendingPathComponent("conversation_summaries.db").path
            var agDb: OpaquePointer?
            if sqlite3_open(agDbPath, &agDb) == SQLITE_OK {
                sqlite3_exec(agDb, "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT);", nil, nil, nil)
                sqlite3_exec(agDb, "INSERT INTO conversation_summaries VALUES ('\(agId)', 'Calendar Agent');", nil, nil, nil)
                sqlite3_close(agDb)
            }

            // Codex state_5.sqlite (含原始长提示词) + session_index.jsonl (多条历史含重命名与空值)
            let cxDbPath = cxHome.appendingPathComponent("state_5.sqlite").path
            var cxDb: OpaquePointer?
            if sqlite3_open(cxDbPath, &cxDb) == SQLITE_OK {
                sqlite3_exec(cxDb, "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, archived INTEGER, cwd TEXT, rollout_path TEXT);", nil, nil, nil)
                sqlite3_exec(cxDb, "INSERT INTO threads VALUES ('\(cxId)', 'RAW-PROMPT-LONG', 0, '/tmp', '');", nil, nil, nil)
                sqlite3_close(cxDb)
            }
            let cxIdx = cxHome.appendingPathComponent("session_index.jsonl")
            let idxLines = [
                "{\"id\":\"\(cxId)\",\"thread_name\":\"Old Example\",\"updated_at\":\"2026-12-30T01:01:01.000Z\"}",
                "{broken-json",
                "{\"id\":\"\(cxId)\",\"thread_name\":\"   \",\"updated_at\":\"2026-12-30T01:01:02.000Z\"}",
                "{\"id\":\"\(cxId)\",\"thread_name\":\"Archive review\",\"updated_at\":\"2026-12-30T01:01:03.000Z\"}",
            ].joined(separator: "\n") + "\n"
            try? idxLines.write(to: cxIdx, atomically: true, encoding: .utf8)

            // OpenCode session_v2
            var ocDb: OpaquePointer?
            if sqlite3_open(ocDbUrl.path, &ocDb) == SQLITE_OK {
                sqlite3_exec(ocDb, "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER);", nil, nil, nil)
                sqlite3_exec(ocDb, "INSERT INTO session_v2 VALUES ('\(ocId)', 'OpenCode Native Title', NULL);", nil, nil, nil)
                sqlite3_close(ocDb)
            }

            func writeT(_ id: String, _ obj: [String: Any]) {
                let d = sHome.appendingPathComponent("dispatches/\(id)")
                try? fm.createDirectory(at: d, withIntermediateDirectories: true)
                if let data = try? JSONSerialization.data(withJSONObject: obj) {
                    try? data.write(to: d.appendingPathComponent("task.json"))
                }
            }
            writeT("t1111111111111111111111111111111", ["task": "t1111111111111111111111111111111", "status": "working", "targetAgent": "agy", "targetSession": agId, "callerAgent": "codex", "callerSession": cxId, "updatedAt": 1798630100])
            writeT("t2222222222222222222222222222222", ["task": "t2222222222222222222222222222222", "status": "done", "targetAgent": "codex", "targetSession": cxId, "callerAgent": "agy", "callerSession": agId, "updatedAt": 1798630099])
            writeT("t3333333333333333333333333333333", ["task": "t3333333333333333333333333333333", "status": "done", "targetAgent": "agy", "targetSession": agUnnamed, "callerAgent": "cli", "callerSession": "", "updatedAt": 1798630098])
            writeT("t4444444444444444444444444444444", ["task": "t4444444444444444444444444444444", "status": "done", "targetAgent": "opencode", "targetSession": ocId, "callerAgent": "cli", "callerSession": "", "updatedAt": 1798630097])

            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            let prevCx = getenv("CODEX_HOME").map { String(cString: $0) }
            let prevBrain = getenv("AGY_BRAIN_DIR").map { String(cString: $0) }
            let prevOc = getenv("OPENCODE_DB_PATH").map { String(cString: $0) }
            setenv("SYNAPSE_HOME", sHome.path, 1)
            setenv("CODEX_HOME", cxHome.path, 1)
            setenv("AGY_BRAIN_DIR", brain.path, 1)
            setenv("OPENCODE_DB_PATH", ocDbUrl.path, 1)

            // Phase 1: 正常读取
            DispatchTaskSummary.invalidateSessionMetaCache()
            let r1 = DispatchTaskSummary.loadRecent(limit: 20)
            let p1Ag = r1.first { $0.task == "t1111111111111111111111111111111" }
            let p1Cx = r1.first { $0.task == "t2222222222222222222222222222222" }
            let p1Un = r1.first { $0.task == "t3333333333333333333333333333333" }
            let p1Oc = r1.first { $0.task == "t4444444444444444444444444444444" }
            let activeFast = DispatchTaskSummary.countActiveTasks()

            // Phase 2: 独占锁模拟数据库繁忙 -> 必须保留上一次可信名，绝不退回 RAW-AGENT-INSTRUCTION
            var lockDb: OpaquePointer?
            if sqlite3_open(agDbPath, &lockDb) == SQLITE_OK {
                sqlite3_exec(lockDb, "BEGIN EXCLUSIVE;", nil, nil, nil)
            }
            DispatchTaskSummary.invalidateSessionMetaCache()
            let r2 = DispatchTaskSummary.loadRecent(limit: 20)
            let p2Ag = r2.first { $0.task == "t1111111111111111111111111111111" }
            if lockDb != nil {
                sqlite3_exec(lockDb, "ROLLBACK;", nil, nil, nil)
                sqlite3_close(lockDb)
            }

            // Phase 3: 改名后立即同步
            var updDb: OpaquePointer?
            if sqlite3_open(agDbPath, &updDb) == SQLITE_OK {
                sqlite3_exec(updDb, "UPDATE conversation_summaries SET title = 'New Calendar' WHERE conversation_id = '\(agId)';", nil, nil, nil)
                sqlite3_close(updDb)
            }
            if let fh = try? FileHandle(forWritingTo: cxIdx) {
                fh.seekToEndOfFile()
                if let d = "{\"id\":\"\(cxId)\",\"thread_name\":\"Fix dispatch titles\",\"updated_at\":\"2026-12-30T01:01:04.000Z\"}\n".data(using: .utf8) {
                    fh.write(d)
                }
                try? fh.close()
            }
            DispatchTaskSummary.invalidateSessionMetaCache()
            let r3 = DispatchTaskSummary.loadRecent(limit: 20)
            let p3Ag = r3.first { $0.task == "t1111111111111111111111111111111" }
            let p3Cx = r3.first { $0.task == "t2222222222222222222222222222222" }

            if let v = prevHome { setenv("SYNAPSE_HOME", v, 1) } else { unsetenv("SYNAPSE_HOME") }
            if let v = prevCx { setenv("CODEX_HOME", v, 1) } else { unsetenv("CODEX_HOME") }
            if let v = prevBrain { setenv("AGY_BRAIN_DIR", v, 1) } else { unsetenv("AGY_BRAIN_DIR") }
            if let v = prevOc { setenv("OPENCODE_DB_PATH", v, 1) } else { unsetenv("OPENCODE_DB_PATH") }
            DispatchTaskSummary.invalidateSessionMetaCache()
            try? fm.removeItem(at: tmpDir)

            let okTitles = (p1Ag?.sessionTitle == "Calendar Agent")
                && (p1Ag?.callerTitle == "Archive review")
                && (p1Cx?.sessionTitle == "Archive review")
                && (p1Cx?.callerTitle == "Calendar Agent")
                && (p1Un?.sessionTitle == nil)
                && !(p1Un?.displayTargetSessionTitle.contains("RAW-AGENT-INSTRUCTION") ?? true)
                && (p1Oc?.sessionTitle == "OpenCode Native Title")
                && (activeFast == 1)
                && (p2Ag?.sessionTitle == "Calendar Agent")
                && (p3Ag?.sessionTitle == "New Calendar")
                && (p3Ag?.callerTitle == "Fix dispatch titles")
                && (p3Cx?.sessionTitle == "Fix dispatch titles")
                && (p3Cx?.callerTitle == "New Calendar")
            check("task_monitor_session_titles_busy_rename_index_and_fallback", okTitles)
        }

        // 16) R8 只读恢复诊断：不创建 worker.lock、严禁复活 interrupted/cancelled/archived/prepared、中英文文案与卡片零重叠
        do {
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-r8-selftest-\(UUID().uuidString)")
            let sHome = tmpDir.appendingPathComponent(".agent-synapse")
            try? fm.createDirectory(at: sHome.appendingPathComponent("dispatches"), withIntermediateDirectories: true)

            func writeRec(_ id: String, _ obj: [String: Any]) {
                let d = sHome.appendingPathComponent("dispatches/\(id)")
                try? fm.createDirectory(at: d, withIntermediateDirectories: true)
                if let data = try? JSONSerialization.data(withJSONObject: obj) {
                    try? data.write(to: d.appendingPathComponent("task.json"))
                }
            }
            let idOrphan = "a1000000000000000000000000000001"
            let idProtoLost = "a2000000000000000000000000000002"
            let idSendCrash = "a3000000000000000000000000000003"
            let idInterrupted = "ee100008000000000000000000000000"
            let idPrepared = "a4000000000000000000000000000004"
            let idArchived = "a5000000000000000000000000000005"
            let idQueuedVerified = "a6000000000000000000000000000006"
            let idUnboundNotQueued = "a7000000000000000000000000000007"

            writeRec(idOrphan, [
                "task": idOrphan, "status": "watching", "targetAgent": "agy", "targetSession": "s1",
                "callerAgent": "codex", "callerSession": "c1", "updatedAt": 1798632005,
                "binding": ["anchor": 10], "pid": Int(ProcessInfo.processInfo.processIdentifier),
            ])
            writeRec(idProtoLost, [
                "task": idProtoLost, "mode": "protocol", "status": "working", "targetAgent": "opencode", "targetSession": "",
                "callerAgent": "codex", "callerSession": "c1", "updatedAt": 1798632004,
            ])
            writeRec(idSendCrash, [
                "task": idSendCrash, "status": "sending", "targetAgent": "agy", "targetSession": "s1",
                "callerAgent": "codex", "callerSession": "c1", "updatedAt": 1798632003,
                "lastWakeMessage": "wake", "sendAttemptedAt": 1798632002,
            ])
            writeRec(idInterrupted, [
                "task": idInterrupted, "status": "interrupted", "event": "interrupted",
                "targetAgent": "agy", "targetSession": "s1", "callerAgent": "codex", "callerSession": "c1",
                "updatedAt": 1798632002, "binding": ["anchor": 4020],
            ])
            writeRec(idPrepared, [
                "task": idPrepared, "status": "prepared", "targetAgent": "agy", "targetSession": "s1",
                "callerAgent": "codex", "callerSession": "c1", "updatedAt": 1798632001,
            ])
            writeRec(idArchived, [
                "task": idArchived, "status": "watching", "targetAgent": "agy", "targetSession": "s1",
                "callerAgent": "codex", "callerSession": "c1", "updatedAt": 1798632000,
                "binding": ["anchor": 12], "archivedAt": 1798632000,
            ])
            writeRec(idQueuedVerified, [
                "task": idQueuedVerified, "status": "queued", "receiptVerified": true,
                "deliveryState": "delivered_verified", "targetAgent": "opencode", "targetSession": "s1",
                "callerAgent": "codex", "callerSession": "c1", "updatedAt": 1798631999,
            ])
            writeRec(idUnboundNotQueued, [
                "task": idUnboundNotQueued, "status": "not_queued", "receiptDetail": "notification_failed",
                "issue": "notification_failed", "targetAgent": "zcode", "targetSession": "z1",
                "callerAgent": "agy", "callerSession": "lead", "updatedAt": 1798631998,
            ])

            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            setenv("SYNAPSE_HOME", sHome.path, 1)
            DispatchTaskSummary.invalidateSessionMetaCache()
            let loaded = DispatchTaskSummary.loadRecent(limit: 20)
            let hasRec = DispatchTaskSummary.hasRecoverableOrWaitingTasks()
            // 仅剩一条提交中断记录时，定时器仍要检查迟到实收。缺凭据、已实收和已归档都不触发。
            let solo = tmpDir.appendingPathComponent("late")
            let soleFile = solo.appendingPathComponent("dispatches/aa000000000000000000000000000001/task.json")
            try? fm.createDirectory(at: soleFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            setenv("SYNAPSE_HOME", solo.path, 1)
            func scheduled(_ values: [String: Any]) -> Bool {
                guard let data = try? JSONSerialization.data(withJSONObject: values) else { return false }
                do { try data.write(to: soleFile) } catch { return false }
                return DispatchTaskSummary.hasRecoverableOrWaitingTasks()
            }
            var late: [String: Any] = ["status": "unknown", "receiptVerified": false, "deliveryState": "submitted_unconfirmed", "lastWakeMessage": "wake"]
            let missing = scheduled(late)
            late["receiptBaseline"] = ["line": 7]
            let pending = scheduled(late)
            late["receiptVerified"] = true
            let verified = scheduled(late)
            late["receiptVerified"] = false
            late["archivedAt"] = 1
            let lateTimerOK = !missing && pending && !verified && !scheduled(late)
            setenv("SYNAPSE_HOME", sHome.path, 1)
            // 断言纯只读：未创建任何 worker.lock
            let noLockCreated = ![idOrphan, idProtoLost, idSendCrash, idInterrupted, idPrepared, idArchived, idQueuedVerified, idUnboundNotQueued].contains {
                fm.fileExists(atPath: sHome.appendingPathComponent("dispatches/\($0)/worker.lock").path)
            }
            if let v = prevHome { setenv("SYNAPSE_HOME", v, 1) } else { unsetenv("SYNAPSE_HOME") }
            DispatchTaskSummary.invalidateSessionMetaCache()
            try? fm.removeItem(at: tmpDir)

            let mOrphan = loaded.first { $0.task == idOrphan }
            let mProto = loaded.first { $0.task == idProtoLost }
            let mSend = loaded.first { $0.task == idSendCrash }
            let mInt = loaded.first { $0.task == idInterrupted }
            let mPrep = loaded.first { $0.task == idPrepared }
            let mArch = loaded.first { $0.task == idArchived }
            let mQueuedVer = loaded.first { $0.task == idQueuedVerified }
            let mUnbound = loaded.first { $0.task == idUnboundNotQueued }
            let zhLabel = L10n.recoveryStateLabel("manual_required", lang: .zh)
            let enLabel = L10n.recoveryStateLabel("manual_required", lang: .en)
            let okR8 = hasRec && lateTimerOK
                && noLockCreated
                && mOrphan?.recoveryState == "needs_watch_recovery"
                && mOrphan?.workerActive == false
                && (mOrphan?.displayRecoveryLine?.isEmpty == false)
                && mProto?.recoveryState == "manual_required"
                && mProto?.recoveryReason == "protocol_worker_lost"
                && mSend?.recoveryState == "manual_required"
                && mSend?.recoveryReason == "send_interrupted_unconfirmed"
                && mInt?.recoveryState == "terminal_interrupted"
                && mInt?.displayRecoveryLine == nil
                && mPrep?.recoveryState == "not_recoverable"
                && mArch?.recoveryState == "archived"
                && mQueuedVer?.recoveryState == "settled"
                && mUnbound?.recoveryState == "not_recoverable"
                && zhLabel == "需人工核查"
                && enLabel == "Manual Check Required"
            check("task_monitor_r8_readonly_recovery_diagnostics_and_guards", okR8)
        }

        // 17) R9 数据反例与界面回归（多句自动摘要防原文落盘、CRLF 恢复、归属与冲突拒显、ZCode 精确消息ID、缓存键隔离、繁忙归档保留、空索引瞬时保留、小数秒排序、OpenCode 新旧表共存、1 item 语法与离线展开渲染只读校验）
        do {
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-r9-selftest-\(UUID().uuidString)")
            let sHome = tmpDir.appendingPathComponent(".agent-synapse")
            let cxHome = tmpDir.appendingPathComponent(".codex")
            let brain = tmpDir.appendingPathComponent(".gemini/antigravity/brain")
            let clProjects = tmpDir.appendingPathComponent(".claude/projects")
            let zDbUrl = tmpDir.appendingPathComponent(".zcode/cli/db/db.sqlite")
            let ocDbUrl = tmpDir.appendingPathComponent(".local/share/opencode/opencode.db")
            for dir in [
                sHome.appendingPathComponent("dispatches"),
                cxHome.appendingPathComponent("sessions"),
                clProjects.appendingPathComponent("demo"),
                zDbUrl.deletingLastPathComponent(),
                ocDbUrl.deletingLastPathComponent(),
            ] {
                try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
            }

            // 17a) 多句自动摘要绝不原样返回完整原文；旧记录无 title 仅 summaryFull 同样安全收敛
            let plainMulti = "核对订单归档。检查异常订单重试结果。通知负责人并记录最后一条备注"
            let autoEx = TaskSummaryExtractor.extract(rawText: plainMulti, explicitTitle: nil)
            let continued = TaskSummaryExtractor.extract(rawText: "核查订单归档流程\n并修复历史摘要回显", explicitTitle: nil)
            let autoNotVerbatim = (autoEx != nil)
                && continued?.full == "核查订单归档流程：并修复历史摘要回显"
                && (autoEx?.full != plainMulti)
                && (autoEx?.display != plainMulti)
                && (autoEx?.full.contains("核对订单归档") == true)
                && (autoEx?.full.contains("最后一条备注") == false)

            // 17b) 构造 AGY/Codex/Claude CRLF、Codex wrong-session & session_meta conflict、Claude sessionId conflict、ZCode wrong-message、OpenCode v1/v2 共存
            let rawText = "核对工单，请联系 alex@example.invalid确认进度，电话 +1 (202) 555-0145，参考 src/module/file.swift，验证 v2.3.7 与 2026-12-30"
            func writeTaskRec(_ id: String, _ obj: [String: Any]) {
                let d = sHome.appendingPathComponent("dispatches/\(id)")
                try? fm.createDirectory(at: d, withIntermediateDirectories: true)
                if let data = try? JSONSerialization.data(withJSONObject: obj) {
                    try? data.write(to: d.appendingPathComponent("task.json"))
                }
            }

            // AGY CRLF
            let agSid = "r9-agy-crlf"
            let agMarker = "[synapse:111111111111111111111111111111a1]\n\n"
            let agFull = agMarker + rawText
            let agFile = brain.appendingPathComponent("\(agSid)/.system_generated/logs/transcript_full.jsonl")
            try? fm.createDirectory(at: agFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            let agRow: [String: Any] = [
                "step_index": 7, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                "content": "<USER_REQUEST>\r\n\(agFull)\r\n</USER_REQUEST>",
            ]
            if let d = try? JSONSerialization.data(withJSONObject: agRow), let s = String(data: d, encoding: .utf8) {
                try? (s + "\r\n").write(to: agFile, atomically: true, encoding: .utf8)
            }
            writeTaskRec("111111111111111111111111111111a1", [
                "task": "111111111111111111111111111111a1", "status": "done", "updatedAt": 1798640100,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "agy", "targetSession": agSid,
                "marker": agMarker, "sha256": TaskSummaryExtractor.sha256Hex(agFull),
                "binding": ["anchor": 7, "transcript": agFile.path],
            ])

            // Codex CRLF + wrong-session + session_meta conflict + archived/empty-index/time-precision
            let cxOkSid = "019c0000-0000-7000-8000-00000000r901"
            let cxConfSid = "019c0000-0000-7000-8000-00000000r902"
            let cxMarker = "[synapse:222222222222222222222222222222b2]\n\n"
            let cxFull = cxMarker + rawText
            let cxOkFile = cxHome.appendingPathComponent("sessions/rollout-\(cxOkSid).jsonl")
            let cxConfFile = cxHome.appendingPathComponent("sessions/rollout-\(cxConfSid).jsonl")
            func writeCodexRollout(_ url: URL, metaId: String) {
                let r1: [String: Any] = ["type": "session_meta", "payload": ["id": metaId]]
                let r2: [String: Any] = [
                    "type": "response_item",
                    "payload": ["type": "message", "role": "user", "content": [["type": "input_text", "text": cxFull]]],
                ]
                if let d1 = try? JSONSerialization.data(withJSONObject: r1),
                   let d2 = try? JSONSerialization.data(withJSONObject: r2),
                   let s1 = String(data: d1, encoding: .utf8),
                   let s2 = String(data: d2, encoding: .utf8) {
                    try? (s1 + "\r\n" + s2 + "\r\n").write(to: url, atomically: true, encoding: .utf8)
                }
            }
            writeCodexRollout(cxOkFile, metaId: cxOkSid)
            writeCodexRollout(cxConfFile, metaId: "019c0000-0000-7000-8000-00000000ffff")
            let cxDbPath = cxHome.appendingPathComponent("state_5.sqlite").path
            var cxDb: OpaquePointer?
            if sqlite3_open(cxDbPath, &cxDb) == SQLITE_OK {
                sqlite3_exec(cxDb, "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, archived INTEGER, cwd TEXT, rollout_path TEXT);", nil, nil, nil)
                sqlite3_exec(cxDb, "INSERT INTO threads VALUES ('\(cxOkSid)', 'RAW', 1, '/tmp', '\(cxOkFile.path)');", nil, nil, nil)
                sqlite3_exec(cxDb, "INSERT INTO threads VALUES ('\(cxConfSid)', 'RAW', 0, '/tmp', '\(cxConfFile.path)');", nil, nil, nil)
                sqlite3_close(cxDb)
            }
            let cxIdx = cxHome.appendingPathComponent("session_index.jsonl")
            try? ("{\"id\":\"\(cxOkSid)\",\"thread_name\":\"Initial Codex\",\"updated_at\":\"2026-12-30T01:01:03.000Z\"}\n")
                .write(to: cxIdx, atomically: true, encoding: .utf8)

            writeTaskRec("222222222222222222222222222222b2", [
                "task": "222222222222222222222222222222b2", "status": "done", "updatedAt": 1798640099,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "codex", "targetSession": cxOkSid,
                "marker": cxMarker, "sha256": TaskSummaryExtractor.sha256Hex(cxFull),
                "binding": ["anchor": 2, "rollout": cxOkFile.path],
            ])
            writeTaskRec("222222222222222222222222222222b3", [
                "task": "222222222222222222222222222222b3", "status": "done", "updatedAt": 1798640098,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "codex", "targetSession": "019c0000-0000-7000-8000-missing00000",
                "marker": cxMarker, "sha256": TaskSummaryExtractor.sha256Hex(cxFull),
                "binding": ["anchor": 2, "rollout": cxOkFile.path],
            ])
            writeTaskRec("222222222222222222222222222222b4", [
                "task": "222222222222222222222222222222b4", "status": "done", "updatedAt": 1798640097,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "codex", "targetSession": cxConfSid,
                "marker": cxMarker, "sha256": TaskSummaryExtractor.sha256Hex(cxFull),
                "binding": ["anchor": 2, "rollout": cxConfFile.path],
            ])

            // Claude CRLF + sessionId conflict + cache targetSession change
            let clOkSid = "cl-r9-ok"
            let clConfSid = "cl-r9-conf"
            let clMarker = "[synapse:333333333333333333333333333333c3]\n\n"
            let clFull = clMarker + rawText
            let clOkFile = clProjects.appendingPathComponent("demo/\(clOkSid).jsonl")
            let clConfFile = clProjects.appendingPathComponent("demo/\(clConfSid).jsonl")
            func writeClaudeFile(_ url: URL, rowSid: String) {
                let r1: [String: Any] = ["type": "assistant", "message": ["role": "assistant", "content": "accepted"]]
                let r2: [String: Any] = [
                    "type": "user", "sessionId": rowSid,
                    "message": ["role": "user", "content": [["type": "text", "text": clFull]]],
                ]
                if let d1 = try? JSONSerialization.data(withJSONObject: r1),
                   let d2 = try? JSONSerialization.data(withJSONObject: r2),
                   let s1 = String(data: d1, encoding: .utf8),
                   let s2 = String(data: d2, encoding: .utf8) {
                    try? (s1 + "\r\n" + s2 + "\r\n").write(to: url, atomically: true, encoding: .utf8)
                }
            }
            writeClaudeFile(clOkFile, rowSid: clOkSid)
            writeClaudeFile(clConfFile, rowSid: "cl-other-session")
            let clCacheTaskId = "333333333333333333333333333333c3"
            writeTaskRec(clCacheTaskId, [
                "task": clCacheTaskId, "status": "done", "updatedAt": 1798640096,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "claude", "targetSession": clOkSid,
                "marker": clMarker, "sha256": TaskSummaryExtractor.sha256Hex(clFull),
                "binding": ["anchor": 2, "jsonl": clOkFile.path],
            ])
            writeTaskRec("333333333333333333333333333333c4", [
                "task": "333333333333333333333333333333c4", "status": "done", "updatedAt": 1798640095,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "claude", "targetSession": clConfSid,
                "marker": clMarker, "sha256": TaskSummaryExtractor.sha256Hex(clFull),
                "binding": ["anchor": 2, "jsonl": clConfFile.path],
            ])

            // ZCode exact message ID check
            let zSid = "z-r9-ok"
            let zMsgId = "msg-r9-exact"
            let zMarker = "[synapse:444444444444444444444444444444d4]\n\n"
            let zFull = zMarker + rawText
            var zDb: OpaquePointer?
            if sqlite3_open(zDbUrl.path, &zDb) == SQLITE_OK {
                sqlite3_exec(zDb, "CREATE TABLE session(id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER, time_deleted INTEGER); CREATE TABLE message(id TEXT, session_id TEXT, sequence INTEGER, data TEXT);", nil, nil, nil)
                let zDataObj: [String: Any] = ["metadata": ["conversationInputIntent": ["text": zFull]]]
                if let d = try? JSONSerialization.data(withJSONObject: zDataObj), let s = String(data: d, encoding: .utf8) {
                    let esc = s.replacingOccurrences(of: "'", with: "''")
                    sqlite3_exec(zDb, "INSERT INTO session VALUES ('\(zSid)', 'ZCode R9', NULL, NULL);", nil, nil, nil)
                    sqlite3_exec(zDb, "INSERT INTO message VALUES ('\(zMsgId)', '\(zSid)', 7, '\(esc)');", nil, nil, nil)
                }
                sqlite3_close(zDb)
            }
            writeTaskRec("444444444444444444444444444444d4", [
                "task": "444444444444444444444444444444d4", "status": "done", "updatedAt": 1798640094,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "zcode", "targetSession": zSid,
                "marker": zMarker, "sha256": TaskSummaryExtractor.sha256Hex(zFull),
                "binding": ["anchor": 7, "message": zMsgId],
            ])
            writeTaskRec("444444444444444444444444444444d5", [
                "task": "444444444444444444444444444444d5", "status": "done", "updatedAt": 1798640093,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "zcode", "targetSession": zSid,
                "marker": zMarker, "sha256": TaskSummaryExtractor.sha256Hex(zFull),
                "binding": ["anchor": 7, "message": "msg-wrong-id"],
            ])

            // OpenCode session_v2 + legacy session coexistence
            let ocSid = "oc-legacy-r9"
            var ocDb: OpaquePointer?
            if sqlite3_open(ocDbUrl.path, &ocDb) == SQLITE_OK {
                sqlite3_exec(ocDb, "CREATE TABLE session_v2(id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER); CREATE TABLE session(id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER);", nil, nil, nil)
                sqlite3_exec(ocDb, "INSERT INTO session VALUES ('\(ocSid)', 'Legacy OpenCode', NULL);", nil, nil, nil)
                sqlite3_close(ocDb)
            }
            writeTaskRec("555555555555555555555555555555e5", [
                "task": "555555555555555555555555555555e5", "status": "done", "updatedAt": 1798640092,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "opencode", "targetSession": ocSid,
                "summary": plainMulti, "summaryFull": plainMulti,
            ])

            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            let prevCx = getenv("CODEX_HOME").map { String(cString: $0) }
            let prevBrain = getenv("AGY_BRAIN_DIR").map { String(cString: $0) }
            let prevCl = getenv("CLAUDE_PROJECTS_DIR").map { String(cString: $0) }
            let prevZ = getenv("ZCODE_DB_PATH").map { String(cString: $0) }
            let prevOc = getenv("OPENCODE_DB_PATH").map { String(cString: $0) }
            setenv("SYNAPSE_HOME", sHome.path, 1)
            setenv("CODEX_HOME", cxHome.path, 1)
            setenv("AGY_BRAIN_DIR", brain.path, 1)
            setenv("CLAUDE_PROJECTS_DIR", clProjects.path, 1)
            setenv("ZCODE_DB_PATH", zDbUrl.path, 1)
            setenv("OPENCODE_DB_PATH", ocDbUrl.path, 1)

            DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)
            let p1 = Dictionary(uniqueKeysWithValues: DispatchTaskSummary.loadRecent(limit: 30).map { ($0.task, $0) })

            // 变更 Claude 任务 targetSession（不清锚点缓存），验证缓存键隔离不泄露旧会话摘要
            writeTaskRec(clCacheTaskId, [
                "task": clCacheTaskId, "status": "done", "updatedAt": 1798640096,
                "callerAgent": "cli", "callerSession": "", "targetAgent": "claude", "targetSession": "cl-new-changed-sid",
                "marker": clMarker, "sha256": TaskSummaryExtractor.sha256Hex(clFull),
                "binding": ["anchor": 2, "jsonl": clOkFile.path],
            ])
            DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: false)
            let p2 = Dictionary(uniqueKeysWithValues: DispatchTaskSummary.loadRecent(limit: 30).map { ($0.task, $0) })

            // 锁住 state_5.sqlite 模拟繁忙：archived 必须保持 true
            var lockDb: OpaquePointer?
            if sqlite3_open(cxDbPath, &lockDb) == SQLITE_OK {
                sqlite3_exec(lockDb, "BEGIN EXCLUSIVE;", nil, nil, nil)
            }
            DispatchTaskSummary.invalidateSessionMetaCache()
            let pBusy = Dictionary(uniqueKeysWithValues: DispatchTaskSummary.loadRecent(limit: 30).map { ($0.task, $0) })
            if lockDb != nil {
                sqlite3_exec(lockDb, "ROLLBACK;", nil, nil, nil)
                sqlite3_close(lockDb)
            }

            // 清空 session_index.jsonl 模拟瞬时重写：必须保留上次可信名 Initial Codex
            try? "".write(to: cxIdx, atomically: true, encoding: .utf8)
            DispatchTaskSummary.invalidateSessionMetaCache()
            let pEmptyIdx = Dictionary(uniqueKeysWithValues: DispatchTaskSummary.loadRecent(limit: 30).map { ($0.task, $0) })

            // 带小数秒 01:01:04.100Z 晚于不带小数秒 01:01:04Z
            let tsLines = [
                "{\"id\":\"\(cxOkSid)\",\"thread_name\":\"New name\",\"updated_at\":\"2026-12-30T01:01:04.100Z\"}",
                "{\"id\":\"\(cxOkSid)\",\"thread_name\":\"Older name\",\"updated_at\":\"2026-12-30T01:01:04Z\"}",
            ].joined(separator: "\n") + "\n"
            try? tsLines.write(to: cxIdx, atomically: true, encoding: .utf8)
            DispatchTaskSummary.invalidateSessionMetaCache()
            let pTime = Dictionary(uniqueKeysWithValues: DispatchTaskSummary.loadRecent(limit: 30).map { ($0.task, $0) })

            // 验证离线展开渲染在隔离目录导出 680/820/920 及 expanded 图，且不修改 config.json
            let renderOut = tmpDir.appendingPathComponent("renders")
            let cfgPath = sHome.appendingPathComponent("config.json")
            let cfgBefore = try? Data(contentsOf: cfgPath)
            let renderOk = MainConsoleWindowController.renderSnapshots(outDir: renderOut.path, includeExpanded: true)
            let cfgAfter = try? Data(contentsOf: cfgPath)
            let expectedRenders = [
                "tasks-zh-680.png", "tasks-en-680.png", "tasks-zh-820.png", "tasks-en-820.png", "tasks-zh-920.png", "tasks-en-920.png",
                "tasks-zh-680-expanded.png", "tasks-en-680-expanded.png", "tasks-zh-820-expanded.png", "tasks-en-820-expanded.png",
            ]
            let rendersExist = renderOk && (cfgBefore == cfgAfter) && expectedRenders.allSatisfy {
                let p = renderOut.appendingPathComponent($0).path
                let sz = (try? fm.attributesOfItem(atPath: p)[.size] as? NSNumber)?.intValue ?? 0
                return sz > 1024
            }

            if let v = prevHome { setenv("SYNAPSE_HOME", v, 1) } else { unsetenv("SYNAPSE_HOME") }
            if let v = prevCx { setenv("CODEX_HOME", v, 1) } else { unsetenv("CODEX_HOME") }
            if let v = prevBrain { setenv("AGY_BRAIN_DIR", v, 1) } else { unsetenv("AGY_BRAIN_DIR") }
            if let v = prevCl { setenv("CLAUDE_PROJECTS_DIR", v, 1) } else { unsetenv("CLAUDE_PROJECTS_DIR") }
            if let v = prevZ { setenv("ZCODE_DB_PATH", v, 1) } else { unsetenv("ZCODE_DB_PATH") }
            if let v = prevOc { setenv("OPENCODE_DB_PATH", v, 1) } else { unsetenv("OPENCODE_DB_PATH") }
            DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)
            try? fm.removeItem(at: tmpDir)

            let pluralOk = (L10n.groupItemsCount(1, lang: .en) == "1 item")
                && (L10n.groupItemsCount(2, lang: .en) == "2 items")
                && (L10n.groupItemsCount(1, active: 1, lang: .en) == "1 active · 1 item")
            let okR9 = autoNotVerbatim
                && (p1["111111111111111111111111111111a1"]?.workSummaryFull?.contains("v2.3.7") == true)
                && (p1["222222222222222222222222222222b2"]?.workSummaryFull?.contains("v2.3.7") == true)
                && (p1["222222222222222222222222222222b3"]?.workSummary == nil)
                && (p1["222222222222222222222222222222b4"]?.workSummary == nil)
                && (p1[clCacheTaskId]?.workSummaryFull?.contains("v2.3.7") == true)
                && (p1["333333333333333333333333333333c4"]?.workSummary == nil)
                && (p1["444444444444444444444444444444d4"]?.workSummaryFull?.contains("v2.3.7") == true)
                && (p1["444444444444444444444444444444d5"]?.workSummary == nil)
                && (p1["555555555555555555555555555555e5"]?.sessionTitle == "Legacy OpenCode")
                && (p1["555555555555555555555555555555e5"]?.workSummaryFull != plainMulti)
                && (p2[clCacheTaskId]?.workSummary == nil)
                && (pBusy["222222222222222222222222222222b2"]?.isArchived == true)
                && (pEmptyIdx["222222222222222222222222222222b2"]?.sessionTitle == "Initial Codex")
                && (pTime["222222222222222222222222222222b2"]?.sessionTitle == "New name")
                && pluralOk
                && rendersExist
            check("task_monitor_r9_data_edge_cases_and_ui_regression", okR9)
        }

        // 归档与恢复共用目录锁。三种入口都必须跳过使用中的记录，解锁后可以正常归档。
        do {
            let fm = FileManager.default
            let home = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            let taskId = String(repeating: "b", count: 32)
            let dir = home.appendingPathComponent("dispatches").appendingPathComponent(taskId)
            let previous = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            defer {
                if let old = previous { setenv("SYNAPSE_HOME", old, 1) } else { unsetenv("SYNAPSE_HOME") }
                try? fm.removeItem(at: home)
            }
            setenv("SYNAPSE_HOME", home.path, 1)
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
            let file = dir.appendingPathComponent("task.json")
            let initial = Data(#"{"status":"done","targetAgent":"agy","targetSession":"group-a"}"#.utf8)
            try? initial.write(to: file)
            let fd = Darwin.open(dir.path, O_RDONLY | O_DIRECTORY | O_EXLOCK | O_NONBLOCK)
            let blocked = fd >= 0
                && !SynapseConfigStore.setTaskArchived(taskId: taskId, archived: true)
                && SynapseConfigStore.archiveAllCompletedTasks() == 0
                && SynapseConfigStore.archiveCompletedSessions().dispatches == 0
                && (try? Data(contentsOf: file)) == initial
            if fd >= 0 { Darwin.close(fd) }
            let unlocked = SynapseConfigStore.archiveCompletedSessions().dispatches == 1
                && SynapseConfigStore.setTaskArchived(taskId: taskId, archived: false)
                && SynapseConfigStore.archiveAllCompletedTasks() == 1
            check("archive_respects_recovery_directory_lock", blocked && unlocked)
        }

        // 19. R10：多轮对话加载、空会话 CLI 标题消重与 route_blocked/paused 状态标签
        do {
            let fm = FileManager.default
            let home = fm.temporaryDirectory.appendingPathComponent("synapse-r10-st-\(UUID().uuidString)")
            let previous = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            defer {
                if let old = previous { setenv("SYNAPSE_HOME", old, 1) } else { unsetenv("SYNAPSE_HOME") }
                try? fm.removeItem(at: home)
            }
            setenv("SYNAPSE_HOME", home.path, 1)
            let d1 = home.appendingPathComponent("dispatches").appendingPathComponent("aaaa1111aaaa1111aaaa1111aaaa1111")
            let d2 = home.appendingPathComponent("dispatches").appendingPathComponent("bbbb2222bbbb2222bbbb2222bbbb2222")
            let convDir = home.appendingPathComponent("conversations")
            try? fm.createDirectory(at: d1, withIntermediateDirectories: true)
            try? fm.createDirectory(at: d2, withIntermediateDirectories: true)
            try? fm.createDirectory(at: convDir, withIntermediateDirectories: true)
            let t1 = #"{"task":"aaaa1111aaaa1111aaaa1111aaaa1111","mode":"protocol","requestedTransport":"cli","status":"route_blocked","callerAgent":"codex","callerSession":"c1","targetAgent":"agy","targetSession":"","summary":"核查路由策略","updatedAt":1700000001}"#
            let t2 = #"{"task":"bbbb2222bbbb2222bbbb2222bbbb2222","mode":"protocol","requestedTransport":"cli","status":"done","callerAgent":"codex","callerSession":"c1","targetAgent":"agy","targetSession":"","updatedAt":1700000002}"#
            let t3 = #"{"task":"cccc3333cccc3333cccc3333cccc3333","returnVia":"inline","status":"done","deliveryState":"inline_ready","inlineReturned":false,"receiptVerified":false,"binding":{"anchor":1},"callerAgent":"codex","callerSession":"c1","targetAgent":"agy","targetSession":"s1","summary":"离线就绪待取","updatedAt":1700000003}"#
            let t4 = #"{"task":"dddd4444dddd4444dddd4444dddd4444","returnVia":"inline","status":"done","deliveryState":"returned_inline","inlineReturned":true,"receiptVerified":false,"binding":{"anchor":1},"callerAgent":"codex","callerSession":"c1","targetAgent":"agy","targetSession":"s1","summary":"已按归属返回","updatedAt":1700000004}"#
            let d3 = home.appendingPathComponent("dispatches").appendingPathComponent("cccc3333cccc3333cccc3333cccc3333")
            let d4 = home.appendingPathComponent("dispatches").appendingPathComponent("dddd4444dddd4444dddd4444dddd4444")
            try? fm.createDirectory(at: d3, withIntermediateDirectories: true)
            try? fm.createDirectory(at: d4, withIntermediateDirectories: true)
            try? Data(t1.utf8).write(to: d1.appendingPathComponent("task.json"))
            try? Data(t2.utf8).write(to: d2.appendingPathComponent("task.json"))
            try? Data(t3.utf8).write(to: d3.appendingPathComponent("task.json"))
            try? Data(t4.utf8).write(to: d4.appendingPathComponent("task.json"))
            let convJson = #"{"conversationId":"conv-r10test01","topic":"双向协同","participants":[{"agent":"agy","session":"s1"},{"agent":"codex","session":"c1"}],"createdAt":1700000001,"updatedAt":1700000003,"messages":[{"messageId":"msg-1","conversationId":"conv-r10test01","kind":"message","fromAgent":"agy","fromSession":"s1","toAgent":"codex","toSession":"c1","status":"woken","deliveryState":"delivered_verified","receiptVerified":true,"summary":"首轮询问","createdAt":1700000001,"updatedAt":1700000001},{"messageId":"msg-2","conversationId":"conv-r10test01","kind":"message","fromAgent":"codex","fromSession":"c1","toAgent":"agy","toSession":"s1","replyToMessageId":"msg-1","status":"woken","deliveryState":"delivered_verified","receiptVerified":true,"summary":"次轮回复","createdAt":1700000002,"updatedAt":1700000002}]}"#
            try? Data(convJson.utf8).write(to: convDir.appendingPathComponent("conv-r10test01.json"))

            let prevLang = L10n.overrideLang
            L10n.overrideLang = .zh
            let loadedTasks = DispatchTaskSummary.loadRecent(limit: 20)
            let byId = Dictionary(uniqueKeysWithValues: loadedTasks.map { ($0.task, $0) })
            let title1 = byId["aaaa1111aaaa1111aaaa1111aaaa1111"]?.displayTargetSessionTitle ?? ""
            let title2 = byId["bbbb2222bbbb2222bbbb2222bbbb2222"]?.displayTargetSessionTitle ?? ""
            let inlineReadyTask = byId["cccc3333cccc3333cccc3333cccc3333"]
            let inlineReturnedTask = byId["dddd4444dddd4444dddd4444dddd4444"]
            let inlineStatesOk = (inlineReadyTask?.recoveryState == "inline_ready")
                && (inlineReadyTask?.statusLabel == "待原请求取回")
                && (inlineReturnedTask?.recoveryState == "settled")
                && (inlineReturnedTask?.statusLabel == "已原请求返回")
            L10n.overrideLang = prevLang
            let convs = ConversationRecord.loadAll(limit: 20)
            let labelsOk = L10n.statusLabel("route_blocked", lang: .zh) == "路由已阻断"
                && L10n.statusLabel("paused", lang: .zh) == "已暂停"
                && L10n.statusLabel("route_blocked", lang: .en) == "Route Blocked"
                && L10n.statusLabel("paused", lang: .en) == "Paused"
                && inlineStatesOk
            let okR10 = (title1 == "核查路由策略")
                && (title2 != title1)
                && title2.contains("bbbb2222")
                && convs.count == 1
                && convs[0].participants.count == 2
                && convs[0].messages.count == 2
                && convs[0].messages[1].replyToMessageId == "msg-1"
                && labelsOk
            check("r10_conversations_empty_cli_titles_and_status_labels", okR10)
        }

        // 20. 菜单栏与侧栏「任务监控台」永久无活跃数字角标与占位（保留内页统计、画布动画与权限警示）
        do {
            let (okBadge, detailBadge) = MainConsoleWindowController.selfTestNoActiveCountBadges()
            check("active_count_badges_removed_menubar_and_sidebar", okBadge, detailBadge)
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

        // 22. 任务监控台双阶段首屏快读、流式锚点恢复、批量 SQLite 变更感知与并发过期回调丢弃
        do {
            let (okPerf, detailPerf) = MainConsoleWindowController.selfTestTwoPhasePerfAndRefresh()
            check("task_monitor_two_phase_perf_and_incremental_enrichment", okPerf, detailPerf)
        }

        // 23. 控制台禁用 Agent 与安全移除托管 MCP 闭环（草稿隔离、保留自定义配置与既有文件、防静默复活、保护用户修改配置、区分需重载宿主）
        do {
            let (okDis, detailDis) = MainConsoleWindowController.selfTestDisableAndMCPIntegrationGuards()
            check("disable_agent_and_safe_mcp_removal_guards", okDis, detailDis)
        }

        // 24. 冷启动拉起前夺焦风险拦截、同名假宿主 Bundle ID 拦截与旧客户端错误回执防误重试（全临时目录，0 实际进程拉起、0 夺焦）
        do {
            let fm = FileManager.default
            let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-r12-selftest-\(UUID().uuidString)")
            let markerURL = tmpDir.appendingPathComponent("should_never_spawn.marker")
            defer { try? fm.removeItem(at: tmpDir) }

            func makeBundle(name: String, bundleId: String, withAsar: Bool) -> URL {
                let appURL = tmpDir.appendingPathComponent(name)
                let macosURL = appURL.appendingPathComponent("Contents/MacOS")
                let resURL = appURL.appendingPathComponent("Contents/Resources")
                try? fm.createDirectory(at: macosURL, withIntermediateDirectories: true)
                try? fm.createDirectory(at: resURL, withIntermediateDirectories: true)
                let plist = """
                <?xml version="1.0" encoding="UTF-8"?>
                <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
                <plist version="1.0"><dict>
                  <key>CFBundleExecutable</key><string>Antigravity</string>
                  <key>CFBundleIdentifier</key><string>\(bundleId)</string>
                  <key>CFBundleName</key><string>Antigravity</string>
                  <key>CFBundlePackageType</key><string>APPL</string>
                </dict></plist>
                """
                try? plist.write(to: appURL.appendingPathComponent("Contents/Info.plist"), atomically: true, encoding: .utf8)
                let exeURL = macosURL.appendingPathComponent("Antigravity")
                try? "#!/bin/sh\necho spawned > '\(markerURL.path)'\nexit 0\n".write(to: exeURL, atomically: true, encoding: .utf8)
                try? fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: exeURL.path)
                if withAsar {
                    try? "asar".write(to: resURL.appendingPathComponent("app.asar"), atomically: true, encoding: .utf8)
                }
                return appURL
            }

            let packagedAgy = makeBundle(name: "PackagedAgy.app", bundleId: "com.google.antigravity", withAsar: true)
            let rRisk = DesktopActor.launchApp(
                appName: "Antigravity",
                appPath: packagedAgy.path,
                noActivate: true,
                allowSelfActivate: false,
                waitComposer: true
            )
            let fakeImpostor = makeBundle(name: "FakeAntigravity.app", bundleId: "com.fake.impostor", withAsar: false)
            let rFake = DesktopActor.launchApp(
                appName: "Antigravity",
                appPath: fakeImpostor.path,
                noActivate: false,
                allowSelfActivate: true,
                waitComposer: true
            )
            let wrongPidResolved = WindowInspector.resolveApp(name: "Antigravity", pid: ProcessInfo.processInfo.processIdentifier)

            // 验证旧长驻 MCP 误写 autoResendAllowed=true 的冷启夺焦记录在监控台仍归为 deferred_manual（不诱导自动重发）
            let isoSyn = tmpDir.appendingPathComponent("syn-home")
            let tdir = isoSyn.appendingPathComponent("dispatches/11223344556677889900aabbccddeeff")
            try? fm.createDirectory(at: tdir, withIntermediateDirectories: true)
            let legacyObj: [String: Any] = [
                "task": "11223344556677889900aabbccddeeff",
                "mode": "desktop",
                "callerAgent": "codex",
                "callerSession": "c1",
                "targetAgent": "agy",
                "targetSession": "a1",
                "status": "deferred_no_flash",
                "deliveryState": "deferred",
                "detail": "cold_start_failed:launch_focus_stolen_no_flash",
                "focusStolen": true,
                "autoResendAllowed": true,
                "binding": ["anchor": 1],
                "updatedAt": Int(Date().timeIntervalSince1970),
            ]
            if let d = try? JSONSerialization.data(withJSONObject: legacyObj) {
                try? d.write(to: tdir.appendingPathComponent("task.json"))
            }
            let unverifiedDir = isoSyn.appendingPathComponent("dispatches/223344556677889900aabbccddeeff00")
            try? fm.createDirectory(at: unverifiedDir, withIntermediateDirectories: true)
            let unverifiedObj: [String: Any] = [
                "task": "223344556677889900aabbccddeeff00",
                "mode": "desktop",
                "callerAgent": "codex",
                "callerSession": "c1",
                "targetAgent": "agy",
                "targetSession": "a1",
                "status": "deferred_no_flash",
                "deliveryState": "deferred",
                "detail": "cold_start_failed:focus_evidence_unverified",
                "noFlash": true,
                "coldStart": ["ok": true, "focusStolen": false],
                "autoResendAllowed": true,
                "binding": ["anchor": 1],
                "updatedAt": Int(Date().timeIntervalSince1970) - 1,
            ]
            if let d = try? JSONSerialization.data(withJSONObject: unverifiedObj) {
                try? d.write(to: unverifiedDir.appendingPathComponent("task.json"))
            }
            let prevSyn = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            setenv("SYNAPSE_HOME", isoSyn.path, 1)
            let loadedAll = DispatchTaskSummary.loadRecentFast(limit: 10)
            let loadedLegacy = loadedAll.first(where: { $0.task == "11223344556677889900aabbccddeeff" })
            let loadedUnverified = loadedAll.first(where: { $0.task == "223344556677889900aabbccddeeff00" })
            if let s = prevSyn { setenv("SYNAPSE_HOME", s, 1) } else { unsetenv("SYNAPSE_HOME") }

            let okR12 = !rRisk.ok
                && rRisk.detail == "preflight_cold_start_focus_risk_no_flash"
                && !rRisk.launched
                && !rRisk.focusStolen
                && !rRisk.activationObserved
                && ((rRisk.guidance ?? "").contains("Antigravity"))
                && !rFake.ok
                && rFake.detail == "bundle_mismatch"
                && !rFake.launched
                && rFake.observedBundleId == "com.fake.impostor"
                && wrongPidResolved == nil
                && !fm.fileExists(atPath: markerURL.path)
                && loadedLegacy?.recoveryState == "deferred_manual"
                && loadedUnverified?.recoveryState == "deferred_manual"
            check(
                "cold_start_prelaunch_risk_and_impostor_guards",
                okR12,
                "risk=\(rRisk.detail) fake=\(rFake.detail) marker=\(fm.fileExists(atPath: markerURL.path)) rec=\(loadedLegacy?.recoveryState ?? "nil") unv=\(loadedUnverified?.recoveryState ?? "nil")"
            )
        }

        // 25. R13 任务监控台真实交互回归（3 项分组/旧配置只读回退/39+9 唯一会话计数/最近 3 条与查看更早/状态筛选/精准搜索/原位单开只读详情/归档隔离/680-820-920 布局）
        do {
            let r13Res = MainConsoleWindowController.selfTestR13TaskMonitorInteractive()
            check("r13_task_monitor_interactive_grouping_history_filter_detail_and_archive", r13Res.0, r13Res.1)
            let read = MainConsoleWindowController.selfTestMonitorRead()
            check("task_monitor_mark_read_scope_persistence_and_new_alert", read.0, read.1)
        }

        // 26. R16 仅 MCP 宿主桥接可折叠热度网格交互、零旧术语与 680/820/920 几何校验、真实隔离单格桥接/取消及 205 任务/105 对话无上限快读搜索回归
        do {
            let r14Res = MainConsoleWindowController.selfTestR14HostBridgeAndUnboundedMonitor()
            check("r14_host_bridge_interactive_and_unbounded_monitor", r14Res.0, r14Res.1)
        }

        // 27. R16 仅 MCP 宿主桥接模型兼容旧快照、仅 MCP 预览过滤与中英文安全撤销弹窗验证
        do {
            let r16Res = MainConsoleWindowController.selfTestR16MCPOnlyBridgeModelAndAlerts()
            check("r16_mcp_only_bridge_model_alerts_and_zero_legacy_terms", r16Res.0, r16Res.1)
        }

        do {
            let result = MainConsoleWindowController.selfTestAppDelivery()
            check("agy_app_delivery_explicit_consent_scope_and_readiness", result.0, result.1)
        }

        // 展开任务时按已确认的请求和回复只读回查，不能消费原调用或借用下一轮的正文。
        do {
            let fm = FileManager.default
            let home = fm.temporaryDirectory.appendingPathComponent("synapse-reply-\(UUID().uuidString)")
            let brain = home.appendingPathComponent("brain").resolvingSymlinksInPath()
            let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
            let prevBrain = getenv("AGY_BRAIN_DIR").map { String(cString: $0) }
            defer {
                if let v = prevHome { setenv("SYNAPSE_HOME", v, 1) } else { unsetenv("SYNAPSE_HOME") }
                if let v = prevBrain { setenv("AGY_BRAIN_DIR", v, 1) } else { unsetenv("AGY_BRAIN_DIR") }
                try? fm.removeItem(at: home)
            }
            setenv("SYNAPSE_HOME", home.path, 1)
            setenv("AGY_BRAIN_DIR", brain.path, 1)
            let tid = String(repeating: "a", count: 32), sid = UUID().uuidString.lowercased()
            let dir = SynapseConfigStore.dispatchesURL.appendingPathComponent(tid)
            let file = dir.appendingPathComponent("task.json")
            let logs = brain.appendingPathComponent("\(sid)/.system_generated/logs")
            try fm.createDirectory(at: dir, withIntermediateDirectories: true)
            try fm.createDirectory(at: logs, withIntermediateDirectories: true)
            let transcript = logs.appendingPathComponent("transcript_full.jsonl").resolvingSymlinksInPath()
            let marker = "[synapse:\(tid)]\n\n", request = marker + "测试"
            let answer = "ACK-RESULT\n第二行 demo@example.org"
            let sha = TaskSummaryExtractor.sha256Hex
            let task: [String: Any] = [
                "task": tid, "targetAgent": "agy", "targetSession": sid, "event": "stop", "status": "done",
                "marker": marker, "sha256": sha(request), "replySequence": 42, "replySha256": sha(answer),
                "binding": ["transcript": transcript.path, "anchor": 40] as [String: Any],
                "returnVia": "inline", "inlineReturned": false
            ]
            let start: [String: Any] = ["step_index": 40, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "content": "<USER_REQUEST>\r\n\(request)\r\n</USER_REQUEST>"]
            let end: [String: Any] = ["step_index": 42, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "content": "\(answer)\n"]
            func row(_ base: [String: Any], _ changes: [String: Any]) -> [String: Any] {
                base.merging(changes) { _, new in new }
            }
            func matches(_ rows: [[String: Any]], _ changes: [String: Any] = [:], visible: Bool = false) throws -> Bool {
                let original = try JSONSerialization.data(withJSONObject: row(task, changes))
                try original.write(to: file)
                var bytes = Data()
                for line in rows {
                    bytes.append(try JSONSerialization.data(withJSONObject: line))
                    bytes.append(10)
                }
                try bytes.write(to: transcript)
                let detail = DispatchTaskSummary.loadTaskDetailReadOnly(taskId: tid)
                let intact = try Data(contentsOf: file) == original && Data(contentsOf: transcript) == bytes
                let displayed = detail.resultVerification == .verified && detail.resultText == "ACK-RESULT\n第二行 [REDACTED]"
                return intact && (visible ? displayed : detail.resultText == nil && detail.resultVerification != .verified)
            }
            let callback: [String: Any] = ["step_index": 41, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                                          "status": "DONE", "content": "child finished"]
            let proof = sha("41:\(sha("child finished"))\n")
            let ok = try matches([start, end, row(start, ["step_index": 43]), row(end, ["step_index": 44, "content": "another"])], visible: true)
                && matches([start, callback, end], ["callbackSha256": proof], visible: true)
                && matches([start, callback, end])
                && matches([start, row(callback, ["content": "different"]), end], ["callbackSha256": proof])
                && matches([start, row(start, ["step_index": 41]), end])
                && matches([start, start, end]) && matches([start, end, end])
                && matches([start, end, row(end, ["step_index": 43, "content": "changed"])])
                && matches([start, end], ["targetSession": UUID().uuidString.lowercased()])
                && matches([start, end], ["status": "cancelled"]) && matches([start, end], ["executionIssue": "failure"])
                && matches([start, end], ["sha256": sha("wrong")]) && matches([start, end], ["replySha256": sha("wrong")])
                && matches([start, row(end, ["tool_calls": [["name": "test"]]])])
            check("agy_verified_reply_read_only_in_task_detail", ok)
        } catch {
            check("agy_verified_reply_read_only_in_task_detail", false, String(describing: error))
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
    let expandedFlag = args.contains("--expanded")
    let positional = args.dropFirst().filter { !$0.hasPrefix("--") }
    let outDir = positional.first ?? "/tmp/synapse-console-render"
    let ok = MainConsoleWindowController.renderSnapshots(outDir: outDir, includeExpanded: expandedFlag)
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
