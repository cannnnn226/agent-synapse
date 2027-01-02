// macOS 独立离线真实 Electron 验收，仅定向操作自己刚创建的不可见隔离测试窗口。
// 用法：swift tests/electron_readback/run.swift <Electron.app> [--report <report.json>]
import AppKit
import ApplicationServices
import CryptoKit
import Darwin
import Foundation

struct CaseReport: Codable {
    let name: String
    let scenario: String
    let status: String // passed | failed | blocked
    let detail: String
    let utf16Length: Int
    let commandSamples: Int
    let focusStolen: Bool
    var postSubmit: PostSubmitEvidence?
}

struct PostSubmitEvidence: Codable {
    let events: [String]
    let receivedCount: Int
    let proofPresent: Bool
    let cause: String?
}

struct SuiteReport: Codable {
    let ok: Bool
    let runner: String
    let transportMode: String
    let callerShellAxTrusted: Bool
    let daemonPid: pid_t?
    let nativeBinary: String
    let nativeBinarySha256: String
    let electronBundle: String
    let passed: Int
    let blocked: Int
    let failed: Int
    let total: Int
    let cases: [CaseReport]
}

func require(_ condition: Bool, _ message: String) throws {
    if !condition { throw NSError(domain: "ElectronReadback", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
}

func sha256Hex(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

func sha256Text(_ text: String) -> String {
    sha256Hex(Data(text.utf8))
}

// 普通 CLI 连不上服务会改为本地执行。验收 RPC 时直接使用守护协议，连接、指纹或进程改变均停止。
func daemonCommand(
    _ args: [String], path: String, expectedPID: pid_t?, checkTarget: () throws -> Void
) throws -> (exitCode: Int32, json: [String: Any], samples: Int) {
    struct Reply: Decodable { let exitCode: Int32; let stdout: String }
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    try require(fd >= 0, "RPC socket unavailable")
    let stream = FileHandle(fileDescriptor: fd)
    defer { try? stream.close() }
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8) + [0]
    try require(bytes.count <= MemoryLayout.size(ofValue: addr.sun_path), "RPC socket path too long")
    withUnsafeMutableBytes(of: &addr.sun_path) { $0.copyBytes(from: bytes) }
    let connected = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    try require(connected == 0, "RPC daemon unavailable")
    var pid: pid_t = 0
    var size = socklen_t(MemoryLayout.size(ofValue: pid))
    var one: Int32 = 1
    try require(setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout.size(ofValue: one))) == 0
                && getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &pid, &size) == 0 && pid > 0
                && (expectedPID.map { $0 == pid } ?? (args == ["runtime-info"])), "RPC daemon changed")
    try checkTarget()
    try stream.write(contentsOf: JSONEncoder().encode(["args": args]) + [0x0a])
    let deadline = Date().addingTimeInterval(45)
    var event = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
    var data = Data()
    var samples = 0
    while data.last != 0x0a {
        try checkTarget()
        samples += 1
        try require(Date() < deadline && data.count < 4_194_304, "RPC response timeout or overflow")
        let ready = poll(&event, 1, 10)
        if ready == 0 || (ready < 0 && errno == EINTR) { continue }
        try require(ready > 0, "RPC polling failed")
        let chunk = try stream.read(upToCount: 4096) ?? Data()
        try require(!chunk.isEmpty, "RPC response lost")
        data.append(chunk)
    }
    let response = try JSONDecoder().decode(Reply.self, from: data)
    let json = try JSONSerialization.jsonObject(with: Data(response.stdout.utf8)) as? [String: Any] ?? [:]
    if expectedPID == nil { try require(json["pid"] as? pid_t == pid, "RPC runtime PID mismatch") }
    return (response.exitCode, json, samples)
}

func run() throws {
    let fm = FileManager.default
    let here = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    let env = ProcessInfo.processInfo.environment
    var electronArg: String? = nil
    var reportPath: String? = nil
    var idx = 1
    while idx < CommandLine.arguments.count {
        let a = CommandLine.arguments[idx]
        if a == "--report", idx + 1 < CommandLine.arguments.count {
            reportPath = CommandLine.arguments[idx + 1]
            idx += 2
        } else if electronArg == nil {
            electronArg = a
            idx += 1
        } else {
            idx += 1
        }
    }
    guard let electronPath = electronArg, !electronPath.isEmpty else {
        throw NSError(domain: "ElectronReadback", code: 1, userInfo: [NSLocalizedDescriptionKey: "请提供专用测试 Electron.app 路径"])
    }
    let electron = URL(fileURLWithPath: electronPath).standardizedFileURL
    let native = URL(fileURLWithPath: env["SYNAPSE_GUI_BIN"] ?? "dist/AgentSynapse.app/Contents/MacOS/synapse-gui").standardizedFileURL
    let nativeData = try Data(contentsOf: native)
    let nativeSha = sha256Hex(nativeData)

    for bundle in [electron, native.deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()] {
        try require(Bundle(url: bundle)?.object(forInfoDictionaryKey: "LSUIElement") as? Bool == true,
                    "测试运行时与签名应用都必须默认不注册 Dock 图标")
    }

    // 强制 RPC 时不探测或回退直连。默认仅在直连无权限时改用同一构建的守护进程。
    let callerAxTrusted = AXIsProcessTrusted()
    let hostGuiSocket = env["SYNAPSE_GUI_SOCKET"] ?? (NSHomeDirectory() as NSString).appendingPathComponent("Library/Caches/local.agent-synapse/gui.sock")
    let requireDaemon = env["SYNAPSE_ELECTRON_REQUIRE_DAEMON"] == "1"
    var daemonPID: pid_t?
    let direct = requireDaemon ? nil : try runNativeCommand(args: ["check-permissions"], env: env, checkTarget: {})
    if direct?.json["accessibility"] as? Bool != true {
        let rt = try daemonCommand(["runtime-info"], path: hostGuiSocket, expectedPID: nil, checkTarget: {}).json
        let daemonLoaded = (rt["loadedBinarySha256"] as? String)?.lowercased() ?? ""
        let daemonStale = (rt["stale"] as? Bool) ?? true
        let perms = rt["permissions"] as? [String: Any]
        let daemonAx = (perms?["accessibility"] as? Bool) ?? false
        try require(
            rt["ok"] as? Bool == true && daemonAx && !daemonStale && daemonLoaded == nativeSha.lowercased(),
            "常驻守护进程未匹配本次构建二进制或未就绪(ax=\(daemonAx), stale=\(daemonStale), daemonSha=\(daemonLoaded.prefix(12)), expectedSha=\(nativeSha.prefix(12)))"
        )
        daemonPID = rt["pid"] as? pid_t
    }

    var results: [CaseReport] = []

    func withIsolatedFixture(
        scenario: String,
        title: String,
        extraEnv: [String: String] = [:],
        _ body: (_ dir: URL, _ isolated: [String: String], _ fixture: Process, _ target: NSRunningApplication, _ checkTarget: () throws -> Void) throws -> Void
    ) throws {
        let dir = fm.temporaryDirectory.appendingPathComponent("syn-er-" + UUID().uuidString)
        try fm.createDirectory(at: dir, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: dir) }
        var isolated: [String: String] = [
            "HOME": dir.path,
            "SYNAPSE_HOME": dir.appendingPathComponent("state").path,
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "FIXTURE_TITLE": title,
            "FIXTURE_SCENARIO": scenario,
        ]
        for (k, v) in extraEnv { isolated[k] = v }
        let fixture = Process()
        fixture.executableURL = electron.appendingPathComponent("Contents/MacOS/Electron")
        fixture.arguments = ["--user-data-dir=" + dir.path, here.appendingPathComponent("editor.js").path]
        fixture.environment = isolated
        try fixture.run()
        defer {
            fm.createFile(atPath: dir.appendingPathComponent("stop").path, contents: nil)
            for _ in 0..<60 where fixture.isRunning { usleep(50_000) }
            if fixture.isRunning { fixture.terminate() }
            fixture.waitUntilExit()
        }
        let ready = dir.appendingPathComponent("ready").path
        for _ in 0..<150 where !fm.fileExists(atPath: ready) && fixture.isRunning { usleep(50_000) }
        guard fm.fileExists(atPath: ready),
              let target = NSRunningApplication(processIdentifier: fixture.processIdentifier),
              target.executableURL?.resolvingSymlinksInPath().path == fixture.executableURL?.resolvingSymlinksInPath().path
        else { throw NSError(domain: "ElectronReadback", code: 2, userInfo: [NSLocalizedDescriptionKey: "测试窗口未就绪(\(scenario))"]) }

        func checkTarget() throws {
            try require(
                fixture.isRunning && !target.isActive && target.activationPolicy == .prohibited &&
                    NSWorkspace.shared.frontmostApplication?.processIdentifier != target.processIdentifier,
                "测试应用的后台隔离条件失效(\(scenario))"
            )
        }
        try checkTarget()
        // renderer 已就绪并不保证 AX 标题及正文已挂载。只读等待指定测试窗，不重试写入。
        let readyDeadline = Date().addingTimeInterval(5)
        var last = ""
        repeat {
            usleep(80_000)
            let check = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title, "--dry-run", "--no-flash"],
                env: isolated, checkTarget: checkTarget
            )
            last = check.json["detail"] as? String ?? "missing_detail"
            if last.hasPrefix("dry_run_ready:") || last.hasPrefix("preflight_draft_") ||
                (scenario == "no_composer" && last == "no_composer_found") { break }
            try require(["no_ax_windows", "window_title_not_matched", "no_composer_found"].contains(last),
                        "隔离窗口预检异常 \(scenario) \(last)")
        } while Date() < readyDeadline
        try require(last.hasPrefix("dry_run_ready:") || last.hasPrefix("preflight_draft_") ||
                    (scenario == "no_composer" && last == "no_composer_found"), "隔离窗口未就绪 \(scenario) \(last)")
        try body(dir, isolated, fixture, target, checkTarget)
    }

    func runNativeCommand(
        args: [String],
        env: [String: String],
        checkTarget: () throws -> Void
    ) throws -> (exitCode: Int32, json: [String: Any], samples: Int) {
        if let pid = daemonPID {
            return try daemonCommand(args, path: hostGuiSocket, expectedPID: pid, checkTarget: checkTarget)
        }
        var finalArgs = args
        finalArgs.insert("--direct", at: 1)
        let command = Process()
        command.executableURL = native
        command.arguments = finalArgs
        command.environment = env
        let pipe = Pipe()
        command.standardOutput = pipe
        try command.run()
        defer { if command.isRunning { command.terminate(); command.waitUntilExit() } }
        let deadline = Date().addingTimeInterval(45)
        var samples = 0
        while command.isRunning {
            try checkTarget()
            try require(Date() < deadline, "测试命令超时")
            if let client = NSRunningApplication(processIdentifier: command.processIdentifier) {
                try require(client.activationPolicy != .regular && !client.isActive, "短命令进入 Dock 或前台")
                samples += 1
            }
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.01))
        }
        let raw = pipe.fileHandleForReading.readDataToEndOfFile()
        let json = (try? JSONSerialization.jsonObject(with: raw) as? [String: Any]) ?? [:]
        return (command.terminationStatus, json, samples)
    }

    func makeReportText(_ lengths: [Int], _ headings: [Int]) -> String {
        lengths.enumerated().map { i, n in
            guard n > 0 else { return "" }
            let lead = i == 0 ? "报告" : headings.firstIndex(of: i).map { "\($0 + 1). " } ?? "   - "
            return lead + String(String(repeating: "中文 abc 逐行测试", count: n).prefix(n - lead.count))
        }.joined(separator: "\n")
    }

    // 1) 标准 ProseMirror 真实回读套件（含 8 字、70 字、minimum、plain 1007、flush、indent_139、indent_152）
    do {
        let title = "Synapse-Std-" + UUID().uuidString
        try withIsolatedFixture(scenario: "standard", title: title) { dir, isolated, fixture, _, checkTarget in
            let second = makeReportText([94, 0, 39, 92, 136, 44, 120, 173, 21, 118, 160], [2, 5, 8])
            let cases = [
                ("short_8", "八字核验回执正文"),
                ("short_70", String(repeating: "文", count: 70)),
                ("minimum_indent", "A\n   - B"),
                ("plain_1007", String(repeating: "文", count: 1007)),
                ("flush_1007", second.replacingOccurrences(of: "   - ", with: "abc- ")),
                ("indent_139", makeReportText([94, 0, 26, 116, 86, 98, 49, 121, 153, 28, 226], [2, 6, 9])),
                ("indent_152", second),
            ]
            var receipts = ""
            for (name, text) in cases {
                let res = try runNativeCommand(
                    args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                           "--text", text, "--no-flash", "--timeout", "30"],
                    env: isolated,
                    checkTarget: checkTarget
                )
                let detail = res.json["detail"] as? String ?? "missing_detail"
                try require(detail == "submit_unconfirmed_skylight_cleared", "\(name) 传输异常 \(detail)")
                receipts += sha256Text(text) + "\n"
                let received = try String(contentsOf: dir.appendingPathComponent("received"), encoding: .utf8)
                try require(received == receipts, "\(name) 漏交、重复提交或正文改变")
                results.append(CaseReport(name: name, scenario: "standard", status: "passed", detail: detail, utf16Length: text.utf16.count, commandSamples: res.samples, focusStolen: false))
                print("[PASS] \(name) utf16=\(text.utf16.count) commandSamples=\(res.samples)")
            }
        }
    }

    // 2) 长会话异步延迟回读（400 历史节点 + 45ms DOM 异步回显滞后）
    do {
        let title = "Synapse-Async-" + UUID().uuidString
        let payload = "长会话异步回显样本首段。\n\n1. 列表首项\n   - 缩进明细甲\n   - 缩进明细乙"
        try withIsolatedFixture(scenario: "async_lag", title: title) { dir, isolated, fixture, _, checkTarget in
            let res = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                       "--text", payload, "--no-flash", "--timeout", "30"],
                env: isolated,
                checkTarget: checkTarget
            )
            let detail = res.json["detail"] as? String ?? "missing_detail"
            try require(detail == "submit_unconfirmed_skylight_cleared", "async_lag 传输异常 \(detail)")
            for _ in 0..<20 where !fm.fileExists(atPath: dir.appendingPathComponent("received").path) { usleep(30_000) }
            let received = try String(contentsOf: dir.appendingPathComponent("received"), encoding: .utf8)
            try require(received == sha256Text(payload) + "\n", "async_lag 正文哈希不匹配")
            results.append(CaseReport(name: "long_session_async_lag", scenario: "async_lag", status: "passed", detail: detail, utf16Length: payload.utf16.count, commandSamples: res.samples, focusStolen: false))
            print("[PASS] long_session_async_lag utf16=\(payload.utf16.count)")
        }
    }

    // 先独立核对浏览器收到的 Return、收件正文与最终 DOM，再核对原生证明。
    // 即使原生提前拒签，也等编辑器完成清空，复现“实收且最终为空”仍不能认领的反例。
    let short = String(repeating: "x", count: 47)
    let prefix = "首段\n\n1. 合成列表\n   - 项目一\n   - 项目二\n"
    let long = prefix + String(repeating: "文", count: 1007 - prefix.count)
    let redraw = makeReportText([214, 0, 47, 57, 46, 45, 47, 54, 59, 58, 47, 244, 77], [2, 6, 10, 12])
    let lostFocus = "write_unverified_focus_changed"
    let changed = "content_changed_after_submit"
    let postCases: [(scenario: String, payload: String, events: [String], refusal: String?)] = [
        ("slow_submit", long, ["cleared-DIV"], nil),
        ("changed_after_return", long, ["edited", "cleared-DIV"], changed),
        ("blur_after_return", short, ["cleared-BODY"], nil),
        ("redraw_after_return", redraw, ["redrawn", "cleared-BODY"], nil),
        ("blur_edit_after_return", short, ["edited", "cleared-BODY"], changed),
        ("takeover_after_return", short, ["cleared-TEXTAREA"], lostFocus),
        ("session_after_return", short, ["cleared-BODY"], "write_unverified_session_changed"),
        // 整个控件被替换后，原节点连空值都无法读取。此时不得用新节点的空值补签。
        ("remount_after_return", short, ["remounted", "cleared-BODY"], "clear_unreadable"),
        ("unbound_after_return", short, ["cleared-BODY"], lostFocus),
    ]
    for (scenario, payload, expectedEvents, refusal) in postCases {
        let title = "Synapse-Post-" + UUID().uuidString
        try withIsolatedFixture(scenario: scenario, title: title) { dir, isolated, fixture, target, checkTarget in
            let attempt = "att-" + UUID().uuidString
            let file = dir.appendingPathComponent("submit-proof-\(attempt).json")
            let received = dir.appendingPathComponent("received")
            let log = dir.appendingPathComponent("events")
            var args = ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                        "--text", payload, "--no-flash", "--timeout", "30",
                        "--attempt-id", attempt, "--submit-proof-file", file.path]
            if scenario != "unbound_after_return" { args += ["--session-title", title] }
            let response = try runNativeCommand(args: args, env: isolated, checkTarget: checkTarget)
            let detail = response.json["detail"] as? String ?? "missing_detail"
            let failure = response.json["readbackFailure"] as? [String: Any]
            let cause = failure?["cause"] as? String
            let deadline = Date().addingTimeInterval(3)
            var events: [String] = []
            repeat {
                try checkTarget()
                if fm.fileExists(atPath: log.path) {
                    events = try String(contentsOf: log, encoding: .utf8).split(separator: "\n").map(String.init)
                }
                if events.last?.hasPrefix("cleared-") == true { break }
                usleep(30_000)
            } while Date() < deadline
            let hashes = fm.fileExists(atPath: received.path) ? try String(contentsOf: received, encoding: .utf8) : ""
            let proofs = try fm.contentsOfDirectory(atPath: dir.path).filter { $0.hasPrefix("submit-proof-") }
            let evidence = PostSubmitEvidence(events: events, receivedCount: hashes.split(separator: "\n").count,
                                              proofPresent: !proofs.isEmpty, cause: cause)
            try require(events == ["return"] + expectedEvents, "\(scenario) 回车次数或编辑器状态异常 \(events)")
            let expectedHashes = scenario == "changed_after_return" ? "" : sha256Text(payload) + "\n"
            try require(hashes == expectedHashes, "\(scenario) 漏交、重复提交或正文改变")
            if let refusal = refusal {
                try require(proofs.isEmpty && detail == "submit_unconfirmed" && cause == refusal
                            && failure?["phase"] as? String == "afterSubmit"
                            && failure?["postedUTF16"] as? Int == payload.utf16.count,
                            "\(scenario) 接手后误签或失败原因异常 \(detail) \(cause ?? "-")")
            } else {
                try require(detail == "submit_unconfirmed_skylight_cleared" && proofs == [file.lastPathComponent],
                            "\(scenario) 本次提交证明缺失或重复 \(detail) \(cause ?? "-")")
                let attrs = try fm.attributesOfItem(atPath: file.path)
                try require(attrs[.type] as? FileAttributeType == .typeRegular && attrs[.posixPermissions] as? Int == 0o600
                            && attrs[.ownerAccountID] as? Int == Int(getuid()), "\(scenario) 提交证明权限异常")
                let proof = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any]
                try require(proof?["version"] as? Int == 1 && proof?["attemptId"] as? String == attempt
                            && proof?["expectedSha256"] as? String == sha256Text(payload)
                            && proof?["app"] as? String == target.localizedName && proof?["pid"] as? Int == Int(fixture.processIdentifier)
                            && (daemonPID.map { proof?["daemonPid"] as? pid_t == $0 } ?? true)
                            && proof?["sessionTitle"] as? String == title && proof?["transport"] as? String == "skylight"
                            && proof?["submitObserved"] as? Bool == true && proof?["submitDetail"] as? String == detail,
                            "\(scenario) 提交证明未正确绑定本次操作")
            }
            results.append(CaseReport(name: scenario, scenario: scenario, status: "passed", detail: detail,
                                      utf16Length: payload.utf16.count, commandSamples: response.samples,
                                      focusStolen: false, postSubmit: evidence))
            print("[PASS] \(scenario) utf16=\(payload.utf16.count) proof=\(evidence.proofPresent) cause=\(cause ?? "-")")
        }
    }

    // 3) 已有草稿保护 + 附件保护（均严格拦截、零写、零提交）
    for (scen, expectedDetail) in [("draft", "preflight_draft_not_empty"), ("attachment", "preflight_draft_has_attachments")] {
        let title = "Synapse-Guard-\(scen)-" + UUID().uuidString
        try withIsolatedFixture(scenario: scen, title: title) { dir, isolated, fixture, _, checkTarget in
            let res = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                       "--text", "should-not-write", "--no-flash", "--timeout", "15"],
                env: isolated,
                checkTarget: checkTarget
            )
            let detail = res.json["detail"] as? String ?? "missing_detail"
            try require(detail == expectedDetail && !fm.fileExists(atPath: dir.appendingPathComponent("received").path),
                        "\(scen) 未按预期拦截: \(detail)")
            results.append(CaseReport(name: "guard_\(scen)_blocked", scenario: scen, status: "passed", detail: detail, utf16Length: 16, commandSamples: res.samples, focusStolen: false))
            print("[PASS] guard_\(scen)_blocked detail=\(detail)")
        }
    }

    // 4) 写中篡改/截断反例（严格拦截、零提交、零盲删）
    do {
        let title = "Synapse-Trunc-" + UUID().uuidString
        let payload = "第一段用于触发写中篡改拦截的长文本内容一二三四五六七八九十，确保超过二十四字。"
        try withIsolatedFixture(scenario: "truncation", title: title) { dir, isolated, fixture, _, checkTarget in
            let res = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                       "--text", payload, "--no-flash", "--timeout", "20"],
                env: isolated,
                checkTarget: checkTarget
            )
            let detail = res.json["detail"] as? String ?? "missing_detail"
            let blockedOk = detail == "chunk_overwrite_detected" || detail == "text_truncated_or_mismatch"
            try require(blockedOk && !fm.fileExists(atPath: dir.appendingPathComponent("received").path),
                        "truncation 未按预期拦截: \(detail)")
            results.append(CaseReport(name: "truncation_overwrite_blocked", scenario: "truncation", status: "passed", detail: detail, utf16Length: payload.utf16.count, commandSamples: res.samples, focusStolen: false))
            print("[PASS] truncation_overwrite_blocked detail=\(detail)")
        }
    }

    // 5) 双页面隐藏页不阻断活动页 + 真无输入框严格报 no_composer_found
    do {
        let title = "Synapse-Dual-" + UUID().uuidString
        let payload = "双页面隐藏离屏节点不误报验证\n\n   - 正常活动输入框投递"
        try withIsolatedFixture(scenario: "dual_page", title: title) { dir, isolated, fixture, _, checkTarget in
            let res = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                       "--text", payload, "--no-flash", "--timeout", "25"],
                env: isolated,
                checkTarget: checkTarget
            )
            let detail = res.json["detail"] as? String ?? "missing_detail"
            try require(detail == "submit_unconfirmed_skylight_cleared", "dual_page 传输异常 \(detail)")
            let received = try String(contentsOf: dir.appendingPathComponent("received"), encoding: .utf8)
            try require(received == sha256Text(payload) + "\n", "dual_page 哈希不一致")
            results.append(CaseReport(name: "dual_page_hidden_pane_ok", scenario: "dual_page", status: "passed", detail: detail, utf16Length: payload.utf16.count, commandSamples: res.samples, focusStolen: false))
            print("[PASS] dual_page_hidden_pane_ok")
        }

        let noCompTitle = "Synapse-NoComp-" + UUID().uuidString
        try withIsolatedFixture(scenario: "no_composer", title: noCompTitle) { dir, isolated, fixture, _, checkTarget in
            let res = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", noCompTitle,
                       "--text", "no-composer-check", "--no-flash", "--timeout", "15"],
                env: isolated,
                checkTarget: checkTarget
            )
            let detail = res.json["detail"] as? String ?? "missing_detail"
            try require(detail == "no_composer_found" && !fm.fileExists(atPath: dir.appendingPathComponent("received").path),
                        "no_composer 未按预期拦截: \(detail)")
            results.append(CaseReport(name: "real_missing_composer_blocked", scenario: "no_composer", status: "passed", detail: detail, utf16Length: 17, commandSamples: res.samples, focusStolen: false))
            print("[PASS] real_missing_composer_blocked detail=\(detail)")
        }
    }

    // 6) 真实 Electron 重挂场景：[42,0,16] 单 AXGroup 两 AXStaticText + 顶层 \n\n + 焦点停在 AXWebArea
    //    6a) 始终通过本次验证的签名应用核验：真实残文在草稿检查与 bg-send 中被精准识别并拦截（零覆写、零重发）
    //    6b) 仅当当前调用终端具备直接辅助功能权限时，进一步编译独立 remount_case 实测 0,0 起始光标 + AXSelectedText=noValue/AXStringForRange 一次性撤回与防重放；否则如实报 blocked（绝不伪报通过）
    do {
        let title = "Synapse-Remount-" + UUID().uuidString
        let rid = String(repeating: "c", count: 32)
        try withIsolatedFixture(
            scenario: "remount_start_caret",
            title: title,
            extraEnv: ["FIXTURE_RID": rid]
        ) { dir, isolated, fixture, _, checkTarget in
            var draftOk = false
            var focusedRole = ""
            var draftSamples = 0
            for _ in 0..<25 {
                let dRes = try runNativeCommand(
                    args: ["draft-check", "--pid", String(fixture.processIdentifier), "--window", title],
                    env: isolated,
                    checkTarget: checkTarget
                )
                draftSamples += dRes.samples
                if (dRes.json["ok"] as? Bool) == true && (dRes.json["allEmpty"] as? Bool) == false && (dRes.json["textAreasFound"] as? Int) == 1 {
                    draftOk = true
                    focusedRole = (dRes.json["focusedRole"] as? String) ?? ""
                    break
                }
                usleep(50_000)
            }
            try require(draftOk, "remount_start_caret 真实残文未被 draft-check 检出")

            let guardSend = try runNativeCommand(
                args: ["bg-send", "--pid", String(fixture.processIdentifier), "--window", title,
                       "--text", "must-not-overwrite-remount-residue", "--no-flash", "--timeout", "15"],
                env: isolated,
                checkTarget: checkTarget
            )
            let guardDetail = guardSend.json["detail"] as? String ?? "missing"
            let guardBlockedOk = (guardDetail == "preflight_draft_not_empty" || guardDetail == "preflight_draft_check_unreadable")
            try require(guardBlockedOk && !fm.fileExists(atPath: dir.appendingPathComponent("received").path),
                        "remount_start_caret 残文未拦截新发送: \(guardDetail)")
            results.append(CaseReport(
                name: "remount_42_0_16_residue_detected_and_blocks_new_send",
                scenario: "remount_start_caret",
                status: "passed",
                detail: "draft_detected(focusedRole=\(focusedRole)),bg_send=\(guardDetail)",
                utf16Length: 60,
                commandSamples: draftSamples + guardSend.samples,
                focusStolen: false
            ))
            print("[PASS] remount_42_0_16_residue_detected_and_blocks_new_send focusedRole=\(focusedRole) bg_send=\(guardDetail)")

            // 无条件先校验 remount_case 独立多文件编译（不需要 AX 权限，杜绝编译回归藏在 blocked 后）
            let repoRoot = here.deletingLastPathComponent().deletingLastPathComponent()
            let buildDir = fm.temporaryDirectory.appendingPathComponent("syn-remount-bin-" + UUID().uuidString)
            try fm.createDirectory(at: buildDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            defer { try? fm.removeItem(at: buildDir) }
            let mainCopy = buildDir.appendingPathComponent("main.swift")
            try fm.copyItem(at: here.appendingPathComponent("remount_case.swift"), to: mainCopy)
            let remountBin = buildDir.appendingPathComponent("remount_case")
            let sourcesDir = repoRoot.appendingPathComponent("native/Sources")
            let swiftc = Process()
            swiftc.executableURL = URL(fileURLWithPath: "/usr/bin/swiftc")
            swiftc.arguments = [
                sourcesDir.appendingPathComponent("Inspector.swift").path,
                sourcesDir.appendingPathComponent("SkyLightDriver.swift").path,
                sourcesDir.appendingPathComponent("AXTree.swift").path,
                sourcesDir.appendingPathComponent("DesktopActor.swift").path,
                mainCopy.path,
                "-o", remountBin.path,
                "-framework", "AppKit",
                "-framework", "ApplicationServices",
                "-framework", "CryptoKit",
            ]
            let cErr = Pipe()
            swiftc.standardError = cErr
            try swiftc.run()
            swiftc.waitUntilExit()
            try require(swiftc.terminationStatus == 0, "编译 remount_case 失败: \(String(decoding: cErr.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self))")

            if callerAxTrusted {
                let claimDir = dir.appendingPathComponent("claims")
                try fm.createDirectory(at: claimDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                let proc = Process()
                proc.executableURL = remountBin
                proc.arguments = [String(fixture.processIdentifier), title, claimDir.path, rid]
                proc.environment = isolated
                let outPipe = Pipe()
                let errPipe = Pipe()
                proc.standardOutput = outPipe
                proc.standardError = errPipe
                try proc.run()
                let deadline = Date().addingTimeInterval(45)
                var samples = 0
                while proc.isRunning {
                    try checkTarget()
                    try require(Date() < deadline, "remount_case 超时")
                    samples += 1
                    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.01))
                }
                let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                let errText = String(decoding: errPipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
                try require(proc.terminationStatus == 0, "remount_case 失败: \(errText)")
                let json = (try? JSONSerialization.jsonObject(with: outData) as? [String: Any]) ?? [:]
                try require(
                    (json["ok"] as? Bool) == true
                        && (json["execDetail"] as? String) == "exact_residue_retracted_verified_empty"
                        && (json["execVerifiedEmpty"] as? Bool) == true
                        && (json["replayDetail"] as? String) == "preflight_retract_already_consumed",
                    "remount_case 返回异常: \(json)"
                )
                results.append(CaseReport(
                    name: "remount_42_0_16_start_caret_novalue_retract_and_replay_block",
                    scenario: "remount_start_caret",
                    status: "passed",
                    detail: "guard=\(json["guardWithoutStartCaret"] ?? ""),dry=\(json["dryRun"] ?? ""),exec=\(json["execDetail"] ?? ""),replay=\(json["replayDetail"] ?? "")",
                    utf16Length: 60,
                    commandSamples: samples,
                    focusStolen: false
                ))
                print("[PASS] remount_42_0_16_start_caret_novalue_retract_and_replay_block detail=\(json["execDetail"] ?? "") replay=\(json["replayDetail"] ?? "")")
            } else {
                results.append(CaseReport(
                    name: "remount_42_0_16_start_caret_novalue_retract_and_replay_block",
                    scenario: "remount_start_caret",
                    status: "blocked",
                    detail: "compile_verified_ok;caller_shell_lacks_direct_accessibility_for_unbundled_remount_harness_run_from_ax_trusted_terminal",
                    utf16Length: 60,
                    commandSamples: 0,
                    focusStolen: false
                ))
                print("[BLOCKED] remount_42_0_16_start_caret_novalue_retract_and_replay_block (remount_case compiled cleanly; caller shell lacks direct Accessibility)")
            }
        }
    }

    let passedCount = results.filter { $0.status == "passed" }.count
    let blockedCount = results.filter { $0.status == "blocked" }.count
    let failedCount = results.filter { $0.status == "failed" }.count
    let transportMode = daemonPID == nil ? "direct_ax_trusted" : "verified_daemon_rpc"
    let report = SuiteReport(
        ok: failedCount == 0,
        runner: "tests/electron_readback/run.swift",
        transportMode: transportMode,
        callerShellAxTrusted: callerAxTrusted,
        daemonPid: daemonPID,
        nativeBinary: native.path,
        nativeBinarySha256: nativeSha,
        electronBundle: electron.path,
        passed: passedCount,
        blocked: blockedCount,
        failed: failedCount,
        total: results.count,
        cases: results
    )
    if let rp = reportPath {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        let outUrl = URL(fileURLWithPath: rp).standardizedFileURL
        try fm.createDirectory(at: outUrl.deletingLastPathComponent(), withIntermediateDirectories: true)
        try enc.encode(report).write(to: outUrl)
    }
    print("electron_readback_suite: passed=\(passedCount) blocked=\(blockedCount) failed=\(failedCount) total=\(report.total) transport=\(transportMode)")
}

do {
    try run()
} catch {
    fputs("[FAIL] \(error.localizedDescription)\n", stderr)
    exit(1)
}
