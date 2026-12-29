import AppKit
import Foundation

// MARK: - 统一命令执行器（本地直跑与 GUIServer 守护模式共用）

enum CommandDispatcher {
    static func encodeJSON<T: Encodable>(_ value: T) -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        if let data = try? encoder.encode(value), let text = String(data: data, encoding: .utf8) {
            return text + "\n"
        }
        return "{}\n"
    }

    static func flagValue(_ args: [String], _ names: String...) -> String? {
        for (idx, arg) in args.enumerated() where names.contains(arg) {
            if idx + 1 < args.count { return args[idx + 1] }
        }
        return nil
    }

    static func hasFlag(_ args: [String], _ names: String...) -> Bool {
        args.contains { names.contains($0) }
    }

    static func usageText() -> String {
        """
        synapse-gui — Agent Synapse 零依赖原生 macOS 桌面操控引擎

        用法：
          synapse-gui check-permissions [--prompt]
          synapse-gui idle-seconds
          synapse-gui wait-idle [--min-seconds <秒，默认2.0>] [--timeout <秒，默认10.0>]
          synapse-gui windows [--app <名称>] [--title <子串>] [--all]
          synapse-gui tree --app <名称> [--pid <PID>] [--window <标题子串>] [--depth <N>] [--max-nodes <N>] [--only-interactive]
          synapse-gui draft-check --app <名称> [--pid <PID>] [--window <标题子串>]
          synapse-gui bg-send --app <名称> [--pid <PID>] [--window <标题子串>] (--text <内容> | --file <路径>) [--dry-run]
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
            let res = AXTreeReader.backgroundSend(
                appName: app.localizedName ?? appName ?? "",
                pid: app.processIdentifier,
                windowTitle: flagValue(args, "--window", "--title"),
                sessionTitle: flagValue(args, "--session-title", "--session"),
                text: text,
                dryRun: dryRun,
                allowFlash: hasFlag(args, "--allow-flash")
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
            let res = SynapseNotificationCenter.shared.post(title: title, subtitle: subtitle, body: body, taskId: taskId)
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

        print(failed == 0 ? "synapse-gui selftest: all passed" : "synapse-gui selftest: \(failed) failed")
        return failed == 0 ? 0 : 1
    }
}

// MARK: - 入口分发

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

// 如果命令带有 --stdin，先把标准输入读出来转成 --text 再透传给守护进程
var effectiveArgs = args
if command == "paste" && effectiveArgs.contains("--stdin") {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    if let text = String(data: data, encoding: .utf8) {
        effectiveArgs.removeAll { $0 == "--stdin" }
        effectiveArgs.append(contentsOf: ["--text", text])
    }
}

// 优先经 Unix Domain Socket 转发给已授权的常驻 AgentSynapse.app 执行（所有 Agent 共享唯一 TCC 权限！）
let forceDirect = effectiveArgs.contains("--direct")
if forceDirect {
    effectiveArgs.removeAll { $0 == "--direct" }
}
if !forceDirect, let rpcResp = GUIClient.send(effectiveArgs) {
    print(rpcResp.stdout, terminator: "")
    exit(rpcResp.exitCode)
}

let localResp = CommandDispatcher.execute(effectiveArgs)
print(localResp.stdout, terminator: "")
exit(localResp.exitCode)
