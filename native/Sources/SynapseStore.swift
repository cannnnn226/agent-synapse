import AppKit
import Foundation
import SQLite3

// MARK: - 读写 ~/.agent-synapse/config.json（与 Python CLI 实时共享同一份配置）

enum AgentIconResolver {
    private static var cache: [String: NSImage] = [:]

    /// 优先解析本机已安装的真实 macOS 应用图标（Antigravity / ChatGPT / ZCode / Claude / Terminal 等）
    static func icon(for agentId: String, appName: String) -> NSImage? {
        let key = "\(agentId):\(appName)"
        if let hit = cache[key] { return hit }

        var candidates: [String] = []
        if !appName.isEmpty { candidates.append(appName) }
        switch agentId {
        case "agy": candidates.append("Antigravity")
        case "codex": candidates.append(contentsOf: ["Codex", "ChatGPT"])
        case "zcode": candidates.append("ZCode")
        case "claude": candidates.append(contentsOf: ["Claude", "Terminal"])
        case "cursor": candidates.append(contentsOf: ["Cursor", "Grok Build"])
        case "windsurf": candidates.append(contentsOf: ["Windsurf", "Devin"])
        case "opencode", "gemini": candidates.append("Terminal")
        case "cli", "mcp": candidates.append("Terminal")
        default: candidates.append("Terminal")
        }

        let roots = [
            "/Applications",
            (NSHomeDirectory() as NSString).appendingPathComponent("Applications"),
            "/System/Applications",
            "/System/Applications/Utilities",
        ]
        let fm = FileManager.default
        for name in candidates {
            let bundleName = name.hasSuffix(".app") ? name : "\(name).app"
            for root in roots {
                let path = (root as NSString).appendingPathComponent(bundleName)
                if fm.fileExists(atPath: path) {
                    let img = NSWorkspace.shared.icon(forFile: path)
                    cache[key] = img
                    return img
                }
            }
        }
        return nil
    }
}

struct AgentMeta {
    let id: String
    let title: String
    let subtitle: String
    let glyph: String
    let cliBinary: String?
    let supportsTUI: Bool
    let acpSupportedByAcpx: Bool
    let builtinACP: Bool
    let defaultMode: String
    let defaultApp: String
    let appCandidates: [String]

    var supportsCLI: Bool { cliBinary != nil }
}

/// 动态扫描本机实际已安装的桌面 App、CLI 二进制与 ACP 服务端（带 20s 线程安全缓存）
enum LocalEnvironmentDetector {
    private static let lock = NSLock()
    private static var lastScanTime: TimeInterval = 0
    private static var appCache: [String: Bool] = [:]
    private static var binCache: [String: String?] = [:]
    private static let ttl: TimeInterval = 20.0

    static func invalidateCache() {
        lock.lock()
        lastScanTime = 0
        appCache.removeAll()
        binCache.removeAll()
        lock.unlock()
    }

    private static func checkExpiryLocked() {
        let now = Date().timeIntervalSince1970
        if now - lastScanTime > ttl {
            appCache.removeAll()
            binCache.removeAll()
            lastScanTime = now
        }
    }

    static func appBundlePath(for name: String) -> String? {
        let clean = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return nil }
        let fm = FileManager.default
        let roots = [
            "/Applications",
            (NSHomeDirectory() as NSString).appendingPathComponent("Applications"),
            "/System/Applications",
            "/System/Applications/Utilities",
        ]
        var aliases = [clean]
        if clean == "iTerm2" { aliases.append("iTerm") }
        if clean == "iTerm" { aliases.append("iTerm2") }

        for alias in aliases {
            let bundleName = alias.hasSuffix(".app") ? alias : "\(alias).app"
            for root in roots {
                let path = (root as NSString).appendingPathComponent(bundleName)
                if fm.fileExists(atPath: path) {
                    return path
                }
            }
        }
        return nil
    }

    static func isAppInstalled(_ name: String) -> Bool {
        lock.lock()
        checkExpiryLocked()
        if let hit = appCache[name] {
            lock.unlock()
            return hit
        }
        lock.unlock()

        let found = (appBundlePath(for: name) != nil)
        lock.lock()
        appCache[name] = found
        lock.unlock()
        return found
    }

    static func findExecutable(_ binary: String) -> String? {
        let clean = binary.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return nil }

        lock.lock()
        checkExpiryLocked()
        if let hit = binCache[clean] {
            lock.unlock()
            return hit
        }
        lock.unlock()

        let fm = FileManager.default
        var resolved: String? = nil

        if clean.hasPrefix("/") || clean.hasPrefix("~") {
            let expanded = (clean as NSString).expandingTildeInPath
            if fm.isExecutableFile(atPath: expanded) {
                resolved = expanded
            }
        } else {
            let home = NSHomeDirectory()
            var dirs: [String] = []
            if let envPath = ProcessInfo.processInfo.environment["PATH"], !envPath.isEmpty {
                dirs.append(contentsOf: envPath.split(separator: ":").map(String.init))
            }
            dirs.append(contentsOf: [
                (home as NSString).appendingPathComponent(".local/bin"),
                "/opt/homebrew/bin",
                "/usr/local/bin",
                (home as NSString).appendingPathComponent(".npm-global/bin"),
                (home as NSString).appendingPathComponent(".volta/bin"),
                (home as NSString).appendingPathComponent(".bun/bin"),
                (home as NSString).appendingPathComponent(".cargo/bin"),
                (home as NSString).appendingPathComponent(".asdf/shims"),
                (home as NSString).appendingPathComponent(".mise/shims"),
                (home as NSString).appendingPathComponent("bin"),
                "/usr/bin",
                "/bin",
            ])

            // 扫描 ~/.nvm/versions/node/*/bin（LaunchServices 拉起的 .app 默认 PATH 不含 nvm）
            let nvmNodeDir = (home as NSString).appendingPathComponent(".nvm/versions/node")
            if let versions = try? fm.contentsOfDirectory(atPath: nvmNodeDir) {
                let sorted = versions.sorted { a, b in
                    a.compare(b, options: .numeric) == .orderedDescending
                }
                for v in sorted {
                    dirs.append(((nvmNodeDir as NSString).appendingPathComponent(v) as NSString).appendingPathComponent("bin"))
                }
            }

            var seen = Set<String>()
            for d in dirs where !d.isEmpty && !seen.contains(d) {
                seen.insert(d)
                let candidate = (d as NSString).appendingPathComponent(clean)
                if fm.isExecutableFile(atPath: candidate) {
                    resolved = candidate
                    break
                }
            }
        }

        lock.lock()
        binCache[clean] = resolved
        lock.unlock()
        return resolved
    }

    static let terminalCandidates: [String] = [
        "Terminal", "Wave", "iTerm", "Warp", "Ghostty", "Alacritty", "WezTerm", "Kitty",
    ]

    static func installedApps(for meta: AgentMeta) -> [String] {
        meta.appCandidates.filter { isAppInstalled($0) }
    }

    static func installedTerminals() -> [String] {
        terminalCandidates.filter { isAppInstalled($0) }
    }

    static func installedCLIPath(for meta: AgentMeta) -> String? {
        guard let bin = meta.cliBinary else { return nil }
        return findExecutable(bin)
    }

    static func isACPAvailable(for meta: AgentMeta, customCommand: [String]) -> Bool {
        if let first = customCommand.first, findExecutable(first) != nil {
            return true
        }
        if meta.builtinACP, let bin = meta.cliBinary, findExecutable(bin) != nil {
            return true
        }
        if meta.acpSupportedByAcpx, findExecutable("acpx") != nil {
            return true
        }
        return false
    }

    static func displayLabel(forApp appName: String, totalInstalledCount: Int) -> String {
        guard totalInstalledCount > 1 else { return appName }
        switch appName {
        case "ChatGPT", "Codex", "Claude", "Antigravity", "ZCode", "Grok Build", "Devin", "Windsurf":
            return L10n.t("\(appName)（桌面端）", "\(appName) (Desktop)")
        case "Terminal":
            return L10n.t("Terminal（系统终端）", "Terminal (System)")
        case "Wave", "iTerm", "iTerm2", "Warp", "Ghostty", "WezTerm", "Alacritty", "Kitty":
            return L10n.t("\(appName)（终端）", "\(appName) (Terminal)")
        case "Cursor":
            return L10n.t("Cursor（编辑器）", "Cursor (Editor)")
        default:
            return appName
        }
    }

    static func shortenHomePath(_ path: String) -> String {
        let home = NSHomeDirectory()
        if path.hasPrefix(home) {
            return "~" + path.dropFirst(home.count)
        }
        return path
    }
}

enum SynapseConfigStore {
    static let agents: [AgentMeta] = [
        AgentMeta(
            id: "agy",
            title: "Antigravity",
            subtitle: "agy",
            glyph: "A",
            cliBinary: "agy",
            supportsTUI: false,
            acpSupportedByAcpx: false,
            builtinACP: false,
            defaultMode: "app",
            defaultApp: "Antigravity",
            appCandidates: ["Antigravity"]
        ),
        AgentMeta(
            id: "codex",
            title: "Codex",
            subtitle: "codex",
            glyph: "C",
            cliBinary: "codex",
            supportsTUI: true,
            acpSupportedByAcpx: true,
            builtinACP: false,
            defaultMode: "cli",
            defaultApp: "ChatGPT",
            appCandidates: ["ChatGPT", "Codex"]
        ),
        AgentMeta(
            id: "zcode",
            title: "ZCode",
            subtitle: "zcode",
            glyph: "Z",
            cliBinary: nil,
            supportsTUI: false,
            acpSupportedByAcpx: false,
            builtinACP: false,
            defaultMode: "app",
            defaultApp: "ZCode",
            appCandidates: ["ZCode"]
        ),
        AgentMeta(
            id: "claude",
            title: "Claude Code",
            subtitle: "claude",
            glyph: "Cl",
            cliBinary: "claude",
            supportsTUI: true,
            acpSupportedByAcpx: true,
            builtinACP: false,
            defaultMode: "cli",
            defaultApp: "Claude",
            appCandidates: ["Claude"]
        ),
        AgentMeta(
            id: "opencode",
            title: "OpenCode",
            subtitle: "opencode",
            glyph: "OC",
            cliBinary: "opencode",
            supportsTUI: true,
            acpSupportedByAcpx: true,
            builtinACP: true,
            defaultMode: "acp",
            defaultApp: "",
            appCandidates: []
        ),
        AgentMeta(
            id: "gemini",
            title: "Gemini CLI",
            subtitle: "gemini",
            glyph: "G",
            cliBinary: "gemini",
            supportsTUI: true,
            acpSupportedByAcpx: true,
            builtinACP: true,
            defaultMode: "cli",
            defaultApp: "",
            appCandidates: []
        ),
        AgentMeta(
            id: "cursor",
            title: "Cursor",
            subtitle: "cursor",
            glyph: "Cu",
            cliBinary: "cursor",
            supportsTUI: false,
            acpSupportedByAcpx: false,
            builtinACP: false,
            defaultMode: "app",
            defaultApp: "Grok Build",
            appCandidates: ["Cursor", "Grok Build"]
        ),
        AgentMeta(
            id: "windsurf",
            title: "Windsurf",
            subtitle: "windsurf",
            glyph: "W",
            cliBinary: nil,
            supportsTUI: false,
            acpSupportedByAcpx: false,
            builtinACP: false,
            defaultMode: "app",
            defaultApp: "Devin",
            appCandidates: ["Windsurf", "Devin"]
        ),
    ]

    /// 仅返回本机实际已安装（至少有桌面 App、原生 CLI 或 ACP 后端之一）的 Agent
    static var installedAgents: [AgentMeta] {
        let cfg = load()
        let acpMap = cfg["acpCommands"] as? [String: [String]] ?? [:]
        return agents.filter { meta in
            !LocalEnvironmentDetector.installedApps(for: meta).isEmpty
                || LocalEnvironmentDetector.installedCLIPath(for: meta) != nil
                || LocalEnvironmentDetector.isACPAvailable(for: meta, customCommand: acpMap[meta.id] ?? [])
        }
    }

    static func installedApps(for agentId: String) -> [String] {
        guard let meta = agents.first(where: { $0.id == agentId }) else { return [] }
        return LocalEnvironmentDetector.installedApps(for: meta)
    }

    static func installedCLIPath(for agentId: String) -> String? {
        guard let meta = agents.first(where: { $0.id == agentId }) else { return nil }
        return LocalEnvironmentDetector.installedCLIPath(for: meta)
    }

    static func installedTerminals() -> [String] {
        LocalEnvironmentDetector.installedTerminals()
    }

    /// 仅返回该 Agent 在本机实际可用的通道（未安装 App 不显示 app；未装 CLI/终端不显示 tui；未装 CLI 不显示 cli；未装 ACP 不显示 acp）
    static func availableModes(for agentId: String) -> [String] {
        guard let meta = agents.first(where: { $0.id == agentId }) else { return ["notify"] }
        let cfg = load()
        let acpMap = cfg["acpCommands"] as? [String: [String]] ?? [:]
        var modes: [String] = []
        if !LocalEnvironmentDetector.installedApps(for: meta).isEmpty {
            modes.append("app")
        }
        let hasCLI = LocalEnvironmentDetector.installedCLIPath(for: meta) != nil
        if meta.supportsTUI && hasCLI && !LocalEnvironmentDetector.installedTerminals().isEmpty {
            modes.append("tui")
        }
        if hasCLI {
            modes.append("cli")
        }
        if LocalEnvironmentDetector.isACPAvailable(for: meta, customCommand: acpMap[meta.id] ?? []) {
            modes.append("acp")
        }
        modes.append("notify")
        return modes
    }

    /// 所有本机已安装 Agent 的可用通道并集（用于画布图例，未安装的通道不显示）
    static func allAvailableModesAcrossInstalledAgents() -> [String] {
        let order = ["app", "tui", "cli", "acp", "notify"]
        var present = Set<String>()
        for meta in installedAgents {
            for m in availableModes(for: meta.id) {
                present.insert(m)
            }
        }
        return order.filter { present.contains($0) }
    }

    static var homeDirURL: URL {
        let base: String
        if let custom = ProcessInfo.processInfo.environment["SYNAPSE_HOME"], !custom.isEmpty {
            base = custom
        } else {
            base = (NSHomeDirectory() as NSString).appendingPathComponent(".agent-synapse")
        }
        return URL(fileURLWithPath: base)
    }

    static var configURL: URL {
        homeDirURL.appendingPathComponent("config.json")
    }

    static var dispatchesURL: URL {
        homeDirURL.appendingPathComponent("dispatches")
    }

    static func load() -> [String: Any] {
        var modes: [String: String] = [:]
        var apps: [String: String] = [:]
        var terminals: [String: String] = [:]
        for a in agents {
            modes[a.id] = a.defaultMode
            apps[a.id] = a.defaultApp
            if a.supportsTUI {
                terminals[a.id] = "Terminal"
            }
        }
        var cfg: [String: Any] = [
            "language": "auto",
            "defaultWakeMode": "auto",
            "agentWakeModes": modes,
            "agentApps": apps,
            "agentTerminals": terminals,
            "acpCommands": [String: [String]](),
            "disabledAgents": [String](),
            "minIdleSeconds": 2.0,
            "idleTimeoutSeconds": 12.0,
        ]
        if let data = try? Data(contentsOf: configURL),
           let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if let gb = raw["taskGroupBy"] as? String, ["target", "caller", "status", "flat"].contains(gb) {
                cfg["taskGroupBy"] = gb
            }
            if let lang = raw["language"] as? String {
                let norm = lang.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if ["auto", "zh", "en"].contains(norm) {
                    cfg["language"] = norm
                }
            }
            if let defMode = raw["defaultWakeMode"] as? String {
                cfg["defaultWakeMode"] = normalizeMode(defMode)
            }
            if let rawModes = raw["agentWakeModes"] as? [String: String] {
                for (k, v) in rawModes {
                    modes[k.lowercased()] = normalizeMode(v)
                }
                cfg["agentWakeModes"] = modes
            }
            if let rawApps = raw["agentApps"] as? [String: String] {
                for (k, v) in rawApps {
                    let trimmed = v.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !trimmed.isEmpty {
                        apps[k.lowercased()] = trimmed
                    }
                }
                cfg["agentApps"] = apps
            }
            if let rawTerms = raw["agentTerminals"] as? [String: String] {
                for (k, v) in rawTerms {
                    let trimmed = v.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !trimmed.isEmpty {
                        terminals[k.lowercased()] = trimmed
                    }
                }
                cfg["agentTerminals"] = terminals
            }
            if let rawAcp = raw["acpCommands"] as? [String: [String]] {
                var cleanAcp: [String: [String]] = [:]
                for (k, v) in rawAcp where !v.isEmpty {
                    cleanAcp[k.lowercased()] = v
                }
                cfg["acpCommands"] = cleanAcp
            }
            if let rawDisabled = raw["disabledAgents"] as? [String] {
                cfg["disabledAgents"] = Array(Set(rawDisabled.map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }.filter { !$0.isEmpty })).sorted()
            }
            if let v = raw["minIdleSeconds"] as? Double, v >= 0 {
                cfg["minIdleSeconds"] = v
            }
            if let v = raw["idleTimeoutSeconds"] as? Double, v >= 0 {
                cfg["idleTimeoutSeconds"] = v
            }
        }
        return cfg
    }

    static func currentLanguageSetting() -> String {
        (load()["language"] as? String) ?? "auto"
    }

    static func resolvedLanguage() -> AppLang {
        AppLang.resolve(setting: currentLanguageSetting())
    }

    static func setLanguage(_ lang: String) {
        let norm = lang.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard ["auto", "zh", "en"].contains(norm) else { return }
        var cfg = load()
        cfg["language"] = norm
        save(cfg)
    }

    static func toggleLanguage() -> AppLang {
        let next: AppLang = (resolvedLanguage() == .zh) ? .en : .zh
        setLanguage(next.rawValue)
        return next
    }

    static func normalizeMode(_ raw: String) -> String {
        switch raw.lowercased() {
        case "desktop", "app": return "app"
        case "tui", "terminal": return "tui"
        case "codex_queue", "cli": return "cli"
        case "acp": return "acp"
        case "notify": return "notify"
        case "auto": return "auto"
        default: return "app"
        }
    }

    static func currentDefaultPreset() -> String {
        let activeAgents = installedAgents
        guard !activeAgents.isEmpty else { return "auto" }
        let allApp = activeAgents.allSatisfy { a in
            let avail = availableModes(for: a.id)
            let expected = avail.contains("app") ? "app" : (avail.first ?? "notify")
            return currentMode(for: a.id) == expected
        }
        if allApp { return "app" }
        let allNotify = activeAgents.allSatisfy { currentMode(for: $0.id) == "notify" }
        if allNotify { return "notify" }
        let allDefault = activeAgents.allSatisfy { a in
            let avail = availableModes(for: a.id)
            let expected = avail.contains(a.defaultMode) ? a.defaultMode : (avail.first ?? "notify")
            return currentMode(for: a.id) == expected
        }
        if allDefault { return "auto" }
        return "custom"
    }

    static func currentMode(for agentId: String) -> String {
        let cfg = load()
        let modes = cfg["agentWakeModes"] as? [String: String] ?? [:]
        let avail = availableModes(for: agentId)
        let metaDefault = agents.first(where: { $0.id == agentId })?.defaultMode ?? "app"
        let raw = normalizeMode(modes[agentId] ?? metaDefault)
        let preferred = (raw == "auto") ? metaDefault : raw
        if avail.contains(preferred) {
            return preferred
        }
        if avail.contains(metaDefault) {
            return metaDefault
        }
        return avail.first ?? "notify"
    }

    static func cycleMode(for agentId: String) -> String {
        let order = availableModes(for: agentId)
        guard !order.isEmpty else { return "notify" }
        let cur = currentMode(for: agentId)
        let idx = order.firstIndex(of: cur) ?? 0
        let next = order[(idx + 1) % order.count]
        setMode(agentId: agentId, mode: next)
        return next
    }

    static func currentACPCommand(for agentId: String) -> String {
        let cfg = load()
        let acp = cfg["acpCommands"] as? [String: [String]] ?? [:]
        return (acp[agentId] ?? []).joined(separator: " ")
    }

    static func setACPCommand(agentId: String, commandLine: String) {
        let parts = commandLine.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        var cfg = load()
        var acp = cfg["acpCommands"] as? [String: [String]] ?? [:]
        if parts.isEmpty {
            acp.removeValue(forKey: agentId)
        } else {
            acp[agentId] = parts
        }
        cfg["acpCommands"] = acp
        save(cfg)
    }

    static func mcpConfigSnippet() -> String {
        let binPath = (NSHomeDirectory() as NSString).appendingPathComponent(".local/bin/synapse")
        let cmd = FileManager.default.fileExists(atPath: binPath) ? binPath : "synapse"
        return """
        {
          "mcpServers": {
            "agent-synapse": {
              "command": "\(cmd)",
              "args": ["mcp"]
            }
          }
        }
        """
    }

    static func currentApp(for agentId: String) -> String {
        let cfg = load()
        let apps = cfg["agentApps"] as? [String: String] ?? [:]
        let installed = installedApps(for: agentId)
        if let saved = apps[agentId], installed.contains(saved) {
            return saved
        }
        if let first = installed.first {
            return first
        }
        return apps[agentId] ?? agents.first(where: { $0.id == agentId })?.defaultApp ?? ""
    }

    static func taskGroupBy() -> String {
        (load()["taskGroupBy"] as? String) ?? "target"
    }

    static func setTaskGroupBy(_ mode: String) {
        let allowed = ["target", "caller", "status", "flat"]
        guard allowed.contains(mode) else { return }
        var cfg = load()
        cfg["taskGroupBy"] = mode
        save(cfg)
    }

    static func minIdleSeconds() -> Double {
        (load()["minIdleSeconds"] as? Double) ?? 2.0
    }

    static func idleTimeoutSeconds() -> Double {
        (load()["idleTimeoutSeconds"] as? Double) ?? 12.0
    }

    static func setMode(agentId: String, mode: String) {
        var cfg = load()
        var modes = cfg["agentWakeModes"] as? [String: String] ?? [:]
        let norm = normalizeMode(mode)
        if agentId == "all" {
            cfg["defaultWakeMode"] = norm
            for a in installedAgents {
                let avail = availableModes(for: a.id)
                if norm == "auto" {
                    modes[a.id] = avail.contains(a.defaultMode) ? a.defaultMode : (avail.first ?? "notify")
                } else if avail.contains(norm) {
                    modes[a.id] = norm
                } else {
                    modes[a.id] = avail.first ?? "notify"
                }
            }
        } else {
            let avail = availableModes(for: agentId)
            modes[agentId] = avail.contains(norm) ? norm : (avail.first ?? "notify")
        }
        cfg["agentWakeModes"] = modes
        save(cfg)
    }

    static func setApp(agentId: String, appName: String) {
        let clean = appName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return }
        var cfg = load()
        var apps = cfg["agentApps"] as? [String: String] ?? [:]
        apps[agentId] = clean
        cfg["agentApps"] = apps
        save(cfg)
    }

    static func setIdleThresholds(minIdle: Double, timeout: Double) {
        var cfg = load()
        cfg["minIdleSeconds"] = round(max(0.5, min(minIdle, 30.0)) * 10) / 10
        cfg["idleTimeoutSeconds"] = round(max(2.0, min(timeout, 120.0)) * 10) / 10
        save(cfg)
    }

    static func currentTerminal(for agentId: String) -> String {
        let cfg = load()
        let terms = cfg["agentTerminals"] as? [String: String] ?? [:]
        let installed = installedTerminals()
        if let saved = terms[agentId], installed.contains(saved) {
            return saved
        }
        return installed.first ?? "Terminal"
    }

    static func disabledAgents() -> Set<String> {
        let list = (load()["disabledAgents"] as? [String]) ?? []
        return Set(list.map { $0.lowercased() })
    }

    static func saveRoutingBatch(
        modes: [String: String],
        apps: [String: String],
        terminals: [String: String],
        acpCommands: [String: String],
        disabledAgents: Set<String> = SynapseConfigStore.disabledAgents(),
        minIdle: Double,
        timeout: Double
    ) {
        var cfg = load()
        var mergedModes = cfg["agentWakeModes"] as? [String: String] ?? [:]
        for (k, v) in modes {
            let norm = normalizeMode(v)
            let avail = availableModes(for: k)
            mergedModes[k] = avail.contains(norm) ? norm : (avail.first ?? "notify")
        }
        cfg["agentWakeModes"] = mergedModes

        var mergedApps = cfg["agentApps"] as? [String: String] ?? [:]
        for (k, v) in apps {
            let clean = v.trimmingCharacters(in: .whitespacesAndNewlines)
            if !clean.isEmpty {
                mergedApps[k] = clean
            }
        }
        cfg["agentApps"] = mergedApps

        var mergedTerms = cfg["agentTerminals"] as? [String: String] ?? [:]
        for (k, v) in terminals {
            let clean = v.trimmingCharacters(in: .whitespacesAndNewlines)
            if !clean.isEmpty {
                mergedTerms[k] = clean
            }
        }
        cfg["agentTerminals"] = mergedTerms

        var mergedAcp = cfg["acpCommands"] as? [String: [String]] ?? [:]
        for (k, line) in acpCommands {
            let parts = line.split(whereSeparator: { $0.isWhitespace }).map(String.init)
            if parts.isEmpty {
                mergedAcp.removeValue(forKey: k)
            } else {
                mergedAcp[k] = parts
            }
        }
        cfg["acpCommands"] = mergedAcp
        cfg["disabledAgents"] = disabledAgents.map { $0.lowercased() }.sorted()
        cfg["minIdleSeconds"] = round(max(0.5, min(minIdle, 30.0)) * 10) / 10
        cfg["idleTimeoutSeconds"] = round(max(2.0, min(timeout, 120.0)) * 10) / 10
        save(cfg)
    }

    static func save(_ cfg: [String: Any]) {
        let dir = configURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if let data = try? JSONSerialization.data(withJSONObject: cfg, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: configURL, options: .atomic)
        }
    }

    static func retentionDays() -> Int {
        max(1, (load()["retentionDays"] as? Int) ?? 14)
    }

    static func maxDispatches() -> Int {
        max(10, (load()["maxDispatches"] as? Int) ?? 200)
    }

    private static let protectedPruneStatuses: Set<String> = [
        "prepared", "starting", "watching", "working", "sending",
        "barrier_waiting", "deferred_busy", "deferred_draft", "deferred_window_mismatch",
    ]

    /// 自动或手动清理超期/超量历史派单与临时日志，绝不删除运行中或待重试任务
    @discardableResult
    static func pruneOldRecords(clearAllCompleted: Bool = false) -> (removedDispatches: Int, removedAux: Int, freedBytes: Int64) {
        let fm = FileManager.default
        let dRoot = dispatchesURL
        let now = Date().timeIntervalSince1970
        let days = retentionDays()
        let cap = maxDispatches()
        let cutoff = now - Double(days) * 86400.0

        var removedDispatches = 0
        var removedAux = 0
        var freedBytes: Int64 = 0

        func dirSize(_ url: URL) -> Int64 {
            guard let en = fm.enumerator(at: url, includingPropertiesForKeys: [.fileSizeKey], options: []) else { return 0 }
            var total: Int64 = 0
            for case let fileURL as URL in en {
                if let sz = try? fileURL.resourceValues(forKeys: [.fileSizeKey]).fileSize {
                    total += Int64(sz)
                }
            }
            return total
        }

        if let subs = try? fm.contentsOfDirectory(at: dRoot, includingPropertiesForKeys: [.contentModificationDateKey], options: .skipsHiddenFiles) {
            var terminalEntries: [(Double, URL)] = []
            for sub in subs {
                let tf = sub.appendingPathComponent("task.json")
                guard let data = try? Data(contentsOf: tf),
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                    if let mdate = (try? sub.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate)?.timeIntervalSince1970,
                       now - mdate > 3600 {
                        freedBytes += dirSize(sub)
                        try? fm.removeItem(at: sub)
                        removedDispatches += 1
                    }
                    continue
                }
                let st = (obj["status"] as? String) ?? ""
                if protectedPruneStatuses.contains(st) { continue }
                let ts = Double((obj["updatedAt"] as? Int) ?? (obj["createdAt"] as? Int) ?? Int(now))
                terminalEntries.append((ts, sub))
            }

            terminalEntries.sort { $0.0 > $1.0 }
            for (idx, item) in terminalEntries.enumerated() {
                let (ts, sub) = item
                if clearAllCompleted || ts < cutoff || idx >= cap {
                    freedBytes += dirSize(sub)
                    try? fm.removeItem(at: sub)
                    removedDispatches += 1
                } else {
                    for auxName in ["worker.log", "worker.lock", "launchd.plist"] {
                        let aux = sub.appendingPathComponent(auxName)
                        if fm.fileExists(atPath: aux.path) {
                            if let sz = try? aux.resourceValues(forKeys: [.fileSizeKey]).fileSize {
                                freedBytes += Int64(sz)
                            }
                            try? fm.removeItem(at: aux)
                            removedAux += 1
                        }
                    }
                }
            }
        }

        // 清理超期 Barrier groups 目录
        let gRoot = homeDirURL.appendingPathComponent("groups")
        if let gsubs = try? fm.contentsOfDirectory(at: gRoot, includingPropertiesForKeys: [.contentModificationDateKey], options: .skipsHiddenFiles) {
            for gsub in gsubs {
                let mtime = (try? gsub.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate)?.timeIntervalSince1970 ?? now
                if clearAllCompleted || mtime < cutoff {
                    freedBytes += dirSize(gsub)
                    try? fm.removeItem(at: gsub)
                }
            }
        }

        let stamp = homeDirURL.appendingPathComponent(".last_prune")
        try? "\(Int(now))".write(to: stamp, atomically: true, encoding: .utf8)
        return (removedDispatches, removedAux, freedBytes)
    }

    static func pruneIfDue(minInterval: TimeInterval = 6 * 3600) {
        let stamp = homeDirURL.appendingPathComponent(".last_prune")
        if let raw = try? String(contentsOf: stamp, encoding: .utf8),
           let last = Double(raw.trimmingCharacters(in: .whitespacesAndNewlines)),
           Date().timeIntervalSince1970 - last < minInterval {
            return
        }
        _ = pruneOldRecords(clearAllCompleted: false)
    }

    /// 软归档/恢复单条派单记录（写入或移除 task.json 的 archivedAt，不删文件，可随时恢复）
    @discardableResult
    static func setTaskArchived(taskId: String, archived: Bool) -> Bool {
        let tf = dispatchesURL.appendingPathComponent(taskId).appendingPathComponent("task.json")
        guard let data = try? Data(contentsOf: tf),
              var obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return false
        }
        let st = (obj["status"] as? String) ?? ""
        if archived && ["prepared", "starting", "watching", "working", "sending", "barrier_waiting"].contains(st) {
            return false
        }
        if archived {
            obj["archivedAt"] = Int(Date().timeIntervalSince1970)
        } else {
            obj.removeValue(forKey: "archivedAt")
        }
        if let out = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) {
            try? out.write(to: tf, options: .atomic)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tf.path)
            return true
        }
        return false
    }

    /// 批量将全部已结束且未归档的历史派单软归档（保留运行中与待重试任务）
    @discardableResult
    static func archiveAllCompletedTasks() -> Int {
        let fm = FileManager.default
        guard let subs = try? fm.contentsOfDirectory(at: dispatchesURL, includingPropertiesForKeys: nil, options: .skipsHiddenFiles) else {
            return 0
        }
        var count = 0
        let now = Int(Date().timeIntervalSince1970)
        for sub in subs {
            let tf = sub.appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: tf),
                  var obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
            let st = (obj["status"] as? String) ?? ""
            if protectedPruneStatuses.contains(st) { continue }
            if obj["archivedAt"] != nil { continue }
            obj["archivedAt"] = now
            if let out = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) {
                try? out.write(to: tf, options: .atomic)
                try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tf.path)
                count += 1
            }
        }
        return count
    }

    /// 按会话整体归档：同一会话（按目标会话或按源会话）下所有派单都已结束才归档（含其全部派单）；
    /// 只要会话里还有运行中/待重试的派单，整个会话保持不动，避免一个会话被拆成两半。
    /// dryRun 只统计不写盘，返回 (会话数, 派单数)。
    @discardableResult
    static func archiveCompletedSessions(by groupMode: String = "target", dryRun: Bool = false) -> (sessions: Int, dispatches: Int) {
        let fm = FileManager.default
        guard let subs = try? fm.contentsOfDirectory(at: dispatchesURL, includingPropertiesForKeys: nil, options: .skipsHiddenFiles) else {
            return (0, 0)
        }
        struct Entry { let file: URL; var obj: [String: Any] }
        var groups: [String: [Entry]] = [:]
        for sub in subs {
            let tf = sub.appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: tf),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
            let key: String
            if groupMode == "caller" {
                let agent = (obj["callerAgent"] as? String) ?? "cli"
                let sess = (obj["callerSession"] as? String) ?? ""
                key = sess.isEmpty ? "caller:\(agent):local" : "caller:\(agent):\(sess)"
            } else {
                let agent = (obj["targetAgent"] as? String) ?? ""
                let sess = (obj["targetSession"] as? String) ?? ""
                key = sess.isEmpty ? "one-shot:\(sub.lastPathComponent)" : "\(agent):\(sess)"
            }
            groups[key, default: []].append(Entry(file: tf, obj: obj))
        }
        var sessionCount = 0
        var dispatchCount = 0
        let now = Int(Date().timeIntervalSince1970)
        for (_, entries) in groups {
            if entries.contains(where: { protectedPruneStatuses.contains(($0.obj["status"] as? String) ?? "") }) { continue }
            let pending = entries.filter { $0.obj["archivedAt"] == nil }
            if pending.isEmpty { continue }
            sessionCount += 1
            for var e in pending {
                dispatchCount += 1
                if dryRun { continue }
                e.obj["archivedAt"] = now
                if let out = try? JSONSerialization.data(withJSONObject: e.obj, options: [.prettyPrinted, .sortedKeys]) {
                    try? out.write(to: e.file, options: .atomic)
                    try? fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: e.file.path)
                }
            }
        }
        return (sessionCount, dispatchCount)
    }

    /// 永久清空所有已归档记录（仅删除 archivedAt 非空的派单目录）
    @discardableResult
    static func purgeArchivedTasks() -> (removedDispatches: Int, freedBytes: Int64) {
        let fm = FileManager.default
        guard let subs = try? fm.contentsOfDirectory(at: dispatchesURL, includingPropertiesForKeys: nil, options: .skipsHiddenFiles) else {
            return (0, 0)
        }
        func dirSize(_ url: URL) -> Int64 {
            guard let en = fm.enumerator(at: url, includingPropertiesForKeys: [.fileSizeKey], options: []) else { return 0 }
            var total: Int64 = 0
            for case let fileURL as URL in en {
                if let sz = try? fileURL.resourceValues(forKeys: [.fileSizeKey]).fileSize {
                    total += Int64(sz)
                }
            }
            return total
        }
        var removed = 0
        var freed: Int64 = 0
        for sub in subs {
            let tf = sub.appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: tf),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  obj["archivedAt"] != nil else { continue }
            freed += dirSize(sub)
            try? fm.removeItem(at: sub)
            removed += 1
        }
        return (removed, freed)
    }

    static func modeLabel(_ mode: String) -> String {
        L10n.modeLabel(mode)
    }
}

// MARK: - 读取 ~/.agent-synapse/dispatches 近期跨 Agent 派单记录

struct DispatchTaskSummary {
    let task: String
    let mode: String
    let transport: String?
    let callerAgent: String
    let callerSession: String
    let callerTitle: String?
    let targetAgent: String
    let targetSession: String
    let sessionTitle: String?
    let isArchived: Bool
    let synapseArchivedAt: Int?
    let status: String
    let event: String?
    let updatedAt: Int
    let groupId: String?
    let wakeMode: String?
    let cwd: String?
    let promptPreview: String?
    let resultFilePath: String?

    /// 清洗外部会话标题：去掉换行、Markdown 井号与 Codex 的 `# Files mentioned by the user:` 上下文前缀，确保单行不重叠
    static func sanitizeSingleLineTitle(_ raw: String, maxLen: Int = 44) -> String? {
        let rawLines = raw
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard !rawLines.isEmpty else { return nil }

        // 跳过 Codex 自动注入的 `# Files mentioned by the user:` 区块头，优先提取真正可读标题
        var chosen: String?
        if rawLines.first?.lowercased().hasPrefix("# files mentioned by the user") == true {
            for line in rawLines.dropFirst() {
                if line.hasPrefix("## ") {
                    let clean = line.dropFirst(3).trimmingCharacters(in: .whitespaces)
                    if !clean.isEmpty {
                        chosen = clean
                        break
                    }
                } else if !line.hasPrefix("#") && !line.hasPrefix("```") {
                    chosen = line
                    break
                }
            }
        }
        var text = chosen ?? rawLines.first ?? ""
        while text.hasPrefix("#") {
            text = String(text.dropFirst()).trimmingCharacters(in: .whitespaces)
        }
        // 折叠任何剩余空白为单空格，彻底杜绝多行折行重叠
        let singleLine = text
            .components(separatedBy: .whitespacesAndNewlines)
            .filter { !$0.isEmpty }
            .joined(separator: " ")
        guard !singleLine.isEmpty else { return nil }
        return singleLine.count > maxLen ? String(singleLine.prefix(maxLen)) + "…" : singleLine
    }

    static func invalidateSessionMetaCache() {
        cacheLock.lock()
        sessionMetaCache.removeAll()
        cacheLock.unlock()
    }

    private static func lookupCodexSession(sessionId: String) -> (title: String?, archived: Bool) {
        guard !sessionId.isEmpty else { return (nil, false) }
        let codexHome = ProcessInfo.processInfo.environment["CODEX_HOME"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex")
        let dbPath = (codexHome as NSString).appendingPathComponent("state_5.sqlite")
        guard FileManager.default.fileExists(atPath: dbPath) else { return (nil, false) }
        var db: OpaquePointer?
        guard sqlite3_open_v2("file:\(dbPath)?mode=ro", &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil) == SQLITE_OK else {
            if db != nil { sqlite3_close(db) }
            return (nil, false)
        }
        defer { sqlite3_close(db) }
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(db, "SELECT title, archived FROM threads WHERE id = ? LIMIT 1", -1, &stmt, nil) == SQLITE_OK else {
            return (nil, false)
        }
        defer { sqlite3_finalize(stmt) }
        let SQLITE_TRANSIENT = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        sqlite3_bind_text(stmt, 1, sessionId, -1, SQLITE_TRANSIENT)
        if sqlite3_step(stmt) == SQLITE_ROW {
            var title: String?
            if let cstr = sqlite3_column_text(stmt, 0) {
                title = sanitizeSingleLineTitle(String(cString: cstr), maxLen: 44)
            }
            let archived = sqlite3_column_int(stmt, 1) != 0
            return (title, archived)
        }
        return (nil, false)
    }

    /// 优先读 Antigravity 自己维护的会话标题（与侧栏一致，改名后同步），读不到再退回首条用户输入
    private static func lookupAGYSessionTitle(sessionId: String) -> String? {
        guard !sessionId.isEmpty else { return nil }
        let brain = ProcessInfo.processInfo.environment["AGY_BRAIN_DIR"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain")
        let dbPath = ((brain as NSString).deletingLastPathComponent as NSString).appendingPathComponent("conversation_summaries.db")
        if FileManager.default.fileExists(atPath: dbPath) {
            var db: OpaquePointer?
            if sqlite3_open_v2("file:\(dbPath)?mode=ro", &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil) == SQLITE_OK {
                defer { sqlite3_close(db) }
                var stmt: OpaquePointer?
                if sqlite3_prepare_v2(db, "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1", -1, &stmt, nil) == SQLITE_OK {
                    defer { sqlite3_finalize(stmt) }
                    let T = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
                    sqlite3_bind_text(stmt, 1, sessionId, -1, T)
                    if sqlite3_step(stmt) == SQLITE_ROW, let c = sqlite3_column_text(stmt, 0),
                       let t = sanitizeSingleLineTitle(String(cString: c), maxLen: 44), !t.isEmpty {
                        return t
                    }
                }
            } else if db != nil { sqlite3_close(db) }
        }
        let path = ((brain as NSString).appendingPathComponent(sessionId) as NSString)
            .appendingPathComponent(".system_generated/logs/transcript.jsonl")
        guard let fh = FileHandle(forReadingAtPath: path) else { return nil }
        defer { try? fh.close() }
        let head = fh.readData(ofLength: 8192)
        guard let text = String(data: head, encoding: .utf8) else { return nil }
        for line in text.split(separator: "\n", omittingEmptySubsequences: true).prefix(6) {
            guard let data = line.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (obj["type"] as? String) == "USER_INPUT",
                  let content = obj["content"] as? String else {
                continue
            }
            var clean = content
                .replacingOccurrences(of: "<USER_REQUEST>", with: "")
                .replacingOccurrences(of: "</USER_REQUEST>", with: "")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let lines = clean
                .split(separator: "\n")
                .map { $0.trimmingCharacters(in: .whitespaces) }
                .filter { !$0.isEmpty && !$0.hasPrefix("[synapse:") }
            if let nonUrl = lines.first(where: { !$0.hasPrefix("http://") && !$0.hasPrefix("https://") }) {
                clean = nonUrl
            } else if let first = lines.first {
                clean = first
            }
            if let sanitized = sanitizeSingleLineTitle(clean, maxLen: 42) {
                return sanitized
            }
        }
        return nil
    }

    private static let cacheLock = NSLock()
    private static var sessionMetaCache: [String: (title: String?, archived: Bool, fetchedAt: TimeInterval)] = [:]

    private static func lookupSessionMeta(agent: String, sessionId: String) -> (title: String?, archived: Bool) {
        // 缓存 key 含语言，确保中英文切换后「本机终端 CLI / Local Terminal CLI」等内置标题立即同步更新
        let langKey = L10n.current.rawValue
        let key = "\(langKey):\(agent):\(sessionId)"
        let now = Date().timeIntervalSince1970
        cacheLock.lock()
        if let hit = sessionMetaCache[key], now - hit.fetchedAt < 30.0 {
            cacheLock.unlock()
            return (hit.title, hit.archived)
        }
        cacheLock.unlock()

        let result: (title: String?, archived: Bool)
        switch agent {
        case "zcode":
            result = lookupZCodeSession(sessionId: sessionId)
        case "codex":
            result = lookupCodexSession(sessionId: sessionId)
        case "agy":
            result = (lookupAGYSessionTitle(sessionId: sessionId), false)
        case "cli":
            result = (L10n.t("本机终端 CLI", "Local Terminal CLI"), false)
        case "mcp":
            result = (L10n.t("MCP 协议调用", "MCP Protocol"), false)
        default:
            result = (nil, false)
        }
        cacheLock.lock()
        sessionMetaCache[key] = (result.title, result.archived, now)
        cacheLock.unlock()
        return result
    }

    private static func lookupZCodeSession(sessionId: String) -> (title: String?, archived: Bool) {
        guard !sessionId.isEmpty else { return (nil, false) }
        let dbPath = ProcessInfo.processInfo.environment["ZCODE_DB_PATH"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".zcode/cli/db/db.sqlite")
        guard FileManager.default.fileExists(atPath: dbPath) else { return (nil, false) }
        var db: OpaquePointer?
        let uri = "file:\(dbPath)?mode=ro"
        guard sqlite3_open_v2(uri, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, nil) == SQLITE_OK else {
            if db != nil { sqlite3_close(db) }
            return (nil, false)
        }
        defer { sqlite3_close(db) }
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(db, "SELECT title, time_archived, time_deleted FROM session WHERE id = ? LIMIT 1", -1, &stmt, nil) == SQLITE_OK else {
            return (nil, false)
        }
        defer { sqlite3_finalize(stmt) }
        let SQLITE_TRANSIENT = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        sqlite3_bind_text(stmt, 1, sessionId, -1, SQLITE_TRANSIENT)
        if sqlite3_step(stmt) == SQLITE_ROW {
            var title: String?
            if let cstr = sqlite3_column_text(stmt, 0) {
                title = sanitizeSingleLineTitle(String(cString: cstr), maxLen: 44)
            }
            let archived = sqlite3_column_type(stmt, 1) != SQLITE_NULL || sqlite3_column_type(stmt, 2) != SQLITE_NULL
            return (title, archived)
        }
        return (nil, true)
    }

    static func agentDisplayName(_ agentId: String) -> String {
        switch agentId.lowercased() {
        case "agy": return "Antigravity"
        case "codex": return "Codex"
        case "zcode": return "ZCode"
        case "claude": return "Claude Code"
        case "opencode": return "OpenCode"
        case "gemini": return "Gemini CLI"
        case "cursor": return "Cursor"
        case "windsurf": return "Windsurf"
        case "cli": return L10n.t("本机终端 CLI", "Local Terminal CLI")
        case "mcp": return L10n.t("MCP 协议调用", "MCP Protocol")
        default: return agentId
        }
    }

    static func resolveParticipantDisplayTitle(agent: String, sessionId: String) -> String {
        let meta = lookupSessionMeta(agent: agent, sessionId: sessionId)
        if let t = meta.title, !t.isEmpty { return t }
        let name = agentDisplayName(agent)
        if sessionId.isEmpty { return name }
        let shortId = String(sessionId.prefix(sessionId.hasPrefix("sess_") ? 9 : 8))
        return "\(name) (\(shortId))"
    }

    static func loadRecent(limit: Int = 20) -> [DispatchTaskSummary] {
        let dir = SynapseConfigStore.dispatchesURL.path
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return [] }
        var out: [DispatchTaskSummary] = []
        for name in entries {
            let taskDir = (dir as NSString).appendingPathComponent(name)
            let file = (taskDir as NSString).appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let task = obj["task"] as? String,
                  let caller = obj["callerAgent"] as? String,
                  let target = obj["targetAgent"] as? String,
                  let status = obj["status"] as? String else {
                continue
            }
            let callerSess = obj["callerSession"] as? String ?? ""
            let session = obj["targetSession"] as? String ?? ""
            let mode = obj["mode"] as? String ?? "desktop"
            let resFile = (taskDir as NSString).appendingPathComponent("result.txt")
            let hasRes = FileManager.default.fileExists(atPath: resFile)
            let targetInfo = lookupSessionMeta(agent: target, sessionId: session)
            let callerInfo = lookupSessionMeta(agent: caller, sessionId: callerSess)
            let promptRaw = (obj["prompt"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            out.append(DispatchTaskSummary(
                task: task,
                mode: mode,
                transport: obj["transport"] as? String,
                callerAgent: caller,
                callerSession: callerSess,
                callerTitle: callerInfo.title,
                targetAgent: target,
                targetSession: session,
                sessionTitle: targetInfo.title,
                isArchived: targetInfo.archived,
                synapseArchivedAt: obj["archivedAt"] as? Int,
                status: status,
                event: obj["event"] as? String,
                updatedAt: obj["updatedAt"] as? Int ?? 0,
                groupId: obj["groupId"] as? String,
                wakeMode: obj["wakeMode"] as? String,
                cwd: obj["cwd"] as? String,
                promptPreview: promptRaw.flatMap { sanitizeSingleLineTitle($0, maxLen: 72) },
                resultFilePath: hasRes ? resFile : nil
            ))
        }
        return Array(out.sorted { $0.updatedAt > $1.updatedAt }.prefix(limit))
    }

    var shortTargetSession: String {
        guard !targetSession.isEmpty else { return "" }
        let len = targetSession.hasPrefix("sess_") ? 9 : 8
        return String(targetSession.prefix(len))
    }

    var shortCallerSession: String {
        guard !callerSession.isEmpty else { return "" }
        let len = callerSession.hasPrefix("sess_") ? 9 : 8
        return String(callerSession.prefix(len))
    }

    var isProtocolCLI: Bool {
        mode == "protocol" || transport == "cli" || transport == "acp" || transport == "acpx"
    }

    var cliResumeCommand: String? {
        let dir = cwd ?? NSHomeDirectory()
        let qDir = dir.replacingOccurrences(of: "'", with: "'\\''")
        let hasSid = !targetSession.isEmpty && targetSession != "acp"
        switch targetAgent {
        case "codex":
            return hasSid
                ? "cd '\(qDir)' && codex resume '\(targetSession)'"
                : "cd '\(qDir)' && codex resume --last"
        case "claude":
            return hasSid
                ? "cd '\(qDir)' && claude --resume '\(targetSession)'"
                : "cd '\(qDir)' && claude --continue"
        case "agy":
            return hasSid
                ? "cd '\(qDir)' && agy --conversation '\(targetSession)'"
                : "cd '\(qDir)' && agy --continue"
        default:
            return nil
        }
    }

    var isSynapseArchived: Bool {
        synapseArchivedAt != nil
    }

    var isActive: Bool {
        ["prepared", "starting", "watching", "working", "barrier_waiting"].contains(status)
    }

    var isWarning: Bool {
        ["deferred_busy", "deferred_draft", "deferred_window_mismatch", "interrupted", "needs_input"].contains(status)
    }

    var statusLabel: String {
        L10n.statusLabel(status)
    }

    var targetAppName: String {
        if SynapseConfigStore.currentMode(for: targetAgent) == "tui" {
            return SynapseConfigStore.currentTerminal(for: targetAgent)
        }
        return SynapseConfigStore.currentApp(for: targetAgent)
    }

    var relativeTimeText: String {
        L10n.relativeTime(updatedAt)
    }
}
