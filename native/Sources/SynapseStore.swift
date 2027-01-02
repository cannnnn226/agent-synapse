import AppKit
import CryptoKit
import Darwin
import Foundation
import SQLite3

// MARK: - 读写 ~/.agent-synapse/config.json（与 Python CLI 实时共享同一份配置）

enum AgentIconResolver {
    private static let lock = NSLock()
    private static var cache: [String: NSImage] = [:]

    static func invalidateCache() {
        lock.lock()
        cache.removeAll()
        lock.unlock()
    }

    /// 将 NSImage 同步栅格化为具体位图并校验可见像素，避免 macOS IconServices 异步占位图在首次离屏渲染时变空白
    private static func materializeIcon(_ source: NSImage, pixelSize: Int = 64) -> NSImage? {
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: pixelSize,
            pixelsHigh: pixelSize,
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        ) else { return nil }
        let ptSize = CGFloat(pixelSize) / 2.0
        rep.size = NSSize(width: ptSize, height: ptSize)
        NSGraphicsContext.saveGraphicsState()
        if let ctx = NSGraphicsContext(bitmapImageRep: rep) {
            NSGraphicsContext.current = ctx
            ctx.imageInterpolation = .high
            source.draw(
                in: NSRect(x: 0, y: 0, width: ptSize, height: ptSize),
                from: .zero,
                operation: .sourceOver,
                fraction: 1.0
            )
        }
        NSGraphicsContext.restoreGraphicsState()
        var visiblePixels = 0
        for py in stride(from: 4, to: pixelSize - 4, by: 4) {
            for px in stride(from: 4, to: pixelSize - 4, by: 4) {
                if let c = rep.colorAt(x: px, y: py), c.alphaComponent > 0.15 {
                    visiblePixels += 1
                }
            }
        }
        guard visiblePixels >= 4 else { return nil }
        let out = NSImage(size: NSSize(width: ptSize, height: ptSize))
        out.addRepresentation(rep)
        return out
    }

    /// 直接读取 App 包内 Info.plist 指向的 .icns 资源，完全同步无 IconServices 首次冷启动空白问题
    private static func loadBundleResourceIcon(appPath: String) -> NSImage? {
        let fm = FileManager.default
        let contentsDir = (appPath as NSString).appendingPathComponent("Contents")
        let resDir = (contentsDir as NSString).appendingPathComponent("Resources")
        let plistPath = (contentsDir as NSString).appendingPathComponent("Info.plist")
        var iconNames: [String] = []
        if let data = try? Data(contentsOf: URL(fileURLWithPath: plistPath)),
           let plist = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any] {
            if let f = plist["CFBundleIconFile"] as? String, !f.isEmpty {
                iconNames.append(f)
            }
            if let n = plist["CFBundleIconName"] as? String, !n.isEmpty {
                iconNames.append(n)
            }
        }
        for rawName in iconNames {
            let fileName = rawName.hasSuffix(".icns") ? rawName : "\(rawName).icns"
            let full = (resDir as NSString).appendingPathComponent(fileName)
            if fm.fileExists(atPath: full),
               let img = NSImage(contentsOfFile: full),
               let concrete = materializeIcon(img) {
                return concrete
            }
        }
        return nil
    }

    /// 优先解析本机已安装的真实 macOS 应用图标（Antigravity / ChatGPT / ZCode / Claude / Terminal 等）
    static func icon(for agentId: String, appName: String) -> NSImage? {
        let key = "\(agentId):\(appName)"
        lock.lock()
        if let hit = cache[key] {
            lock.unlock()
            return hit
        }
        lock.unlock()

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
                    if let bundled = loadBundleResourceIcon(appPath: path) {
                        lock.lock()
                        cache[key] = bundled
                        lock.unlock()
                        return bundled
                    }
                    let wsImg = NSWorkspace.shared.icon(forFile: path)
                    if let concrete = materializeIcon(wsImg) {
                        lock.lock()
                        cache[key] = concrete
                        lock.unlock()
                        return concrete
                    }
                    // 若 IconServices 首次冷启动尚未解码，短暂泵送 RunLoop 再尝试一次栅格化
                    RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.04))
                    if let retry = materializeIcon(NSWorkspace.shared.icon(forFile: path)) {
                        lock.lock()
                        cache[key] = retry
                        lock.unlock()
                        return retry
                    }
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

    static let validTaskGroupModes: [String] = ["target", "caller", "conversation"]

    /// 归一化分组模式：仅允许 target / caller / conversation；
    /// 旧配置 status / flat 或非法值回落为 target，绝不写盘！
    static func normalizeTaskGroupBy(_ raw: String?) -> String {
        guard let norm = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              validTaskGroupModes.contains(norm) else {
            return "target"
        }
        return norm
    }

    static func optionalInt(_ raw: Any?) -> Int? {
        if raw == nil || raw is NSNull || raw is Bool { return nil }
        if let v = raw as? Int { return v }
        if let n = raw as? NSNumber { return n.intValue }
        return nil
    }

    static var homeDirURL: URL {
        let base: String
        if let raw = getenv("SYNAPSE_HOME") {
            let s = String(cString: raw)
            if !s.isEmpty {
                base = s
            } else {
                base = (NSHomeDirectory() as NSString).appendingPathComponent(".agent-synapse")
            }
        } else if let custom = ProcessInfo.processInfo.environment["SYNAPSE_HOME"], !custom.isEmpty {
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

    static var conversationsURL: URL {
        homeDirURL.appendingPathComponent("conversations")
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
        var cfg: [String: Any] = [:]
        var rawObj: [String: Any]? = nil
        if let data = try? Data(contentsOf: configURL),
           let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            rawObj = raw
            // 保留原始 config.json 中所有未识别顶层字段，读时绝不写盘
            for (k, v) in raw {
                cfg[k] = v
            }
        }
        cfg["taskGroupBy"] = normalizeTaskGroupBy(rawObj?["taskGroupBy"] as? String)
        cfg["language"] = "auto"
        cfg["defaultWakeMode"] = "auto"
        cfg["agentWakeModes"] = modes
        cfg["agentApps"] = apps
        cfg["agentTerminals"] = terminals
        cfg["acpCommands"] = [String: [String]]()
        cfg["disabledAgents"] = [String]()
        cfg["minIdleSeconds"] = 2.0
        cfg["idleTimeoutSeconds"] = 12.0

        if let raw = rawObj {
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
            if !(raw["minIdleSeconds"] is Bool), let v = raw["minIdleSeconds"] as? Double, v >= 0 {
                cfg["minIdleSeconds"] = v
            }
            if !(raw["idleTimeoutSeconds"] is Bool), let v = raw["idleTimeoutSeconds"] as? Double, v >= 0 {
                cfg["idleTimeoutSeconds"] = v
            }
            if let v = optionalInt(raw["retentionDays"]), v >= 1 {
                cfg["retentionDays"] = v
            }
            if let v = optionalInt(raw["maxDispatches"]), v >= 10 {
                cfg["maxDispatches"] = v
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

    /// 读取当前分组模式：读时无副作用（绝不修改 config.json），旧值 status/flat 返回 "target"。
    static func taskGroupBy() -> String {
        normalizeTaskGroupBy(load()["taskGroupBy"] as? String)
    }

    /// 仅接受 target / caller / conversation；写回 config.json 时必须保留原始文件中未识别的顶层键（如 unrelated）。
    static func setTaskGroupBy(_ mode: String) {
        let norm = mode.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard validTaskGroupModes.contains(norm) else { return }
        var payload: [String: Any]
        if let data = try? Data(contentsOf: configURL),
           let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            payload = raw
        } else {
            payload = [:]
        }
        payload["taskGroupBy"] = norm
        save(payload)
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
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: configURL.path)
        }
    }

    static func retentionDays() -> Int {
        max(1, (load()["retentionDays"] as? Int) ?? 14)
    }

    static func maxDispatches() -> Int {
        max(10, (load()["maxDispatches"] as? Int) ?? 200)
    }

    private static let protectedPruneStatuses: Set<String> = [
        "prepared", "waiting_target", "starting", "watching", "working", "sending",
        "barrier_waiting", "deferred_busy", "deferred_draft", "deferred_window_mismatch",
        "deferred_no_flash", "unsubmitted_residue", "write_unverified", "residue_readonly",
        "submitted_unconfirmed", "not_queued", "watch_failed", "launch_failed",
    ]

    /// 读取当前进程实时环境变量（兼容 setenv/unsetenv 动态隔离测试，不吃 ProcessInfo 启动期缓存）
    static func currentEnvMap() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        for key in ["HOME", "CFFIXED_USER_HOME", "SYNAPSE_HOME", "SYNAPSE_CLI_BIN", "PATH", "PYTHONPATH", "OPENCODE_CONFIG"] {
            if let raw = getenv(key) {
                let s = String(cString: raw)
                if s.isEmpty {
                    env.removeValue(forKey: key)
                } else {
                    env[key] = s
                }
            } else {
                env.removeValue(forKey: key)
            }
        }
        return env
    }

    /// 解析本机 synapse CLI 路径（优先实时 SYNAPSE_CLI_BIN，其次 PATH / 当前 HOME/.local/bin，最后相邻仓库 bin/synapse）
    static func resolveSynapseCLIPath() -> String? {
        let fm = FileManager.default
        if let rawCustom = getenv("SYNAPSE_CLI_BIN") {
            let custom = String(cString: rawCustom)
            if !custom.isEmpty, fm.isExecutableFile(atPath: custom) {
                return custom
            }
        }
        let execURL = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
        var cur = execURL.deletingLastPathComponent()
        for _ in 0..<5 {
            let candidate = cur.appendingPathComponent("bin/synapse").path
            if fm.isExecutableFile(atPath: candidate) {
                return candidate
            }
            cur = cur.deletingLastPathComponent()
        }
        if let found = LocalEnvironmentDetector.findExecutable("synapse") {
            return found
        }
        let curHome = getenv("HOME").map { String(cString: $0) } ?? NSHomeDirectory()
        let localBin = (curHome as NSString).appendingPathComponent(".local/bin/synapse")
        if fm.isExecutableFile(atPath: localBin) {
            return localBin
        }
        return nil
    }

    /// 调用 synapse CLI 子命令并透传当前实时环境变量（严防隔离测试串到真实 HOME）
    static func runSynapseCLI(_ arguments: [String]) -> (exitCode: Int32, json: [String: Any]?, stdout: String) {
        guard let cli = resolveSynapseCLIPath() else {
            return (127, nil, "")
        }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: cli)
        proc.arguments = arguments
        proc.environment = currentEnvMap()
        let outPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = Pipe()
        do {
            try proc.run()
            let data = outPipe.fileHandleForReading.readDataToEndOfFile()
            proc.waitUntilExit()
            let text = String(data: data, encoding: .utf8) ?? ""
            let parsed = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            return (proc.terminationStatus, parsed, text)
        } catch {
            return (1, nil, "")
        }
    }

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

    @_silgen_name("flock")
    private static func bsdDirFlock(_ fd: Int32, _ operation: Int32) -> Int32

    /// 单条及批量归档均与 Python 共用目录锁。占用时跳过，避免界面等待长时间的通知调用。
    private static func lockArchiveDir(_ dir: URL) -> Int32? {
        let fd = Darwin.open(dir.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard fd >= 0 else { return nil }
        guard bsdDirFlock(fd, LOCK_EX | LOCK_NB) == 0 else {
            Darwin.close(fd)
            return nil
        }
        return fd
    }

    private static func readTaskForArchive(_ dir: URL) -> [String: Any]? {
        guard let data = try? Data(contentsOf: dir.appendingPathComponent("task.json")) else { return nil }
        return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
    }

    private static func writeArchive(_ dir: URL, _ value: [String: Any], at time: Int?) -> Bool {
        let file = dir.appendingPathComponent("task.json")
        var obj = value
        if let at = time { obj["archivedAt"] = at } else { obj.removeValue(forKey: "archivedAt") }
        do {
            try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]).write(to: file, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
            return true
        } catch { return false }
    }

    private static let activeArchiveBlockedStatuses: Set<String> = [
        "prepared", "waiting_target", "starting", "watching", "working", "sending", "barrier_waiting",
    ]

    static func isSafeTaskId(_ taskId: String) -> Bool {
        guard !taskId.isEmpty, taskId.count <= 128 else { return false }
        if taskId.contains("/") || taskId.contains("\\") || taskId.contains("..") || taskId.contains("\0") {
            return false
        }
        for scalar in taskId.unicodeScalars {
            let v = scalar.value
            let ok = (v >= 48 && v <= 57) // 0-9
                || (v >= 65 && v <= 90)   // A-Z
                || (v >= 97 && v <= 122)  // a-z
                || v == 45 || v == 95     // - _
            if !ok { return false }
        }
        return true
    }

    static func isSafeConversationId(_ conversationId: String) -> Bool {
        guard conversationId.hasPrefix("conv-"), conversationId.count > 5, conversationId.count <= 128 else {
            return false
        }
        return isSafeTaskId(conversationId)
    }

    private static func lockConversationFile(_ conversationId: String) -> Int32? {
        guard isSafeConversationId(conversationId) else { return nil }
        let root = conversationsURL
        try? FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let lockPath = root.appendingPathComponent("\(conversationId).lock").path
        let fd = Darwin.open(lockPath, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { return nil }
        for attempt in 0..<5 {
            if bsdDirFlock(fd, LOCK_EX | LOCK_NB) == 0 {
                return fd
            }
            if attempt < 4 {
                usleep(10_000)
            }
        }
        Darwin.close(fd)
        return nil
    }

    private static func writeConversationAtomic(_ file: URL, _ value: [String: Any]) -> Bool {
        do {
            let data = try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys])
            try data.write(to: file, options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
            return true
        } catch {
            return false
        }
    }

    @discardableResult
    static func setTaskArchived(taskId: String, archived: Bool) -> Bool {
        guard isSafeTaskId(taskId) else { return false }
        let dir = dispatchesURL.appendingPathComponent(taskId)
        guard let fd = lockArchiveDir(dir) else { return false }
        defer { Darwin.close(fd) }
        guard let obj = readTaskForArchive(dir), let st = obj["status"] as? String else { return false }
        if archived && activeArchiveBlockedStatuses.contains(st) {
            return false
        }
        return writeArchive(dir, obj, at: archived ? Int(Date().timeIntervalSince1970) : nil)
    }

    @discardableResult
    static func archiveAllCompletedTasks() -> Int {
        guard let subs = try? FileManager.default.contentsOfDirectory(at: dispatchesURL, includingPropertiesForKeys: nil, options: .skipsHiddenFiles) else { return 0 }
        var count = 0
        let now = Int(Date().timeIntervalSince1970)
        for sub in subs {
            guard let fd = lockArchiveDir(sub) else { continue }
            defer { Darwin.close(fd) }
            guard let obj = readTaskForArchive(sub), let status = obj["status"] as? String,
                  !protectedPruneStatuses.contains(status), optionalInt(obj["archivedAt"]) == nil else { continue }
            if writeArchive(sub, obj, at: now) { count += 1 }
        }
        return count
    }

    /// 更新既有方法：内部使用 TaskMonitorGrouping.canonicalGroupKey（支持 target / caller / conversation），
    /// 严格隔离 App 与 CLI、空会话单次目标及混合归档状态（只归档未归档的已完成会话，绝不拆运行中会话，绝不误改已归档记录）。
    @discardableResult
    static func archiveCompletedSessions(by groupMode: String = "target", dryRun: Bool = false) -> (sessions: Int, dispatches: Int) {
        let normMode = normalizeTaskGroupBy(groupMode)
        if normMode == "conversation" {
            return archiveCompletedConversations(dryRun: dryRun)
        }
        let fm = FileManager.default
        guard let subs = try? fm.contentsOfDirectory(at: dispatchesURL, includingPropertiesForKeys: nil, options: .skipsHiddenFiles) else {
            return (0, 0)
        }
        var groups: [String: [URL]] = [:]
        for sub in subs {
            guard let obj = readTaskForArchive(sub) else { continue }
            // 仅归集未归档记录，避免混合归档状态下已归档旧记录误阻塞或被误改
            guard optionalInt(obj["archivedAt"]) == nil else { continue }
            let key = TaskMonitorGrouping.canonicalGroupKey(fromRawTaskObj: obj, fallbackTaskId: sub.lastPathComponent, mode: normMode)
            groups[key, default: []].append(sub)
        }
        var sessionCount = 0
        var dispatchCount = 0
        let now = Int(Date().timeIntervalSince1970)
        for key in groups.keys.sorted() {
            guard let entries = groups[key] else { continue }
            var fds: [Int32] = []
            defer { for fd in fds { Darwin.close(fd) } }
            var pending: [(URL, [String: Any])] = []
            var ready = true
            for dir in entries.sorted(by: { $0.path < $1.path }) {
                guard let fd = lockArchiveDir(dir) else { ready = false; break }
                fds.append(fd)
                guard let obj = readTaskForArchive(dir) else {
                    ready = false
                    break
                }
                if optionalInt(obj["archivedAt"]) != nil {
                    continue
                }
                let actualKey = TaskMonitorGrouping.canonicalGroupKey(fromRawTaskObj: obj, fallbackTaskId: dir.lastPathComponent, mode: normMode)
                guard actualKey == key,
                      let status = obj["status"] as? String,
                      !protectedPruneStatuses.contains(status) else {
                    ready = false
                    break
                }
                pending.append((dir, obj))
            }
            guard ready, !pending.isEmpty else { continue }
            let written = dryRun ? pending.count : pending.filter { writeArchive($0.0, $0.1, at: now) }.count
            if written == pending.count { sessionCount += 1 }
            dispatchCount += written
        }
        return (sessionCount, dispatchCount)
    }

    private static func archiveCompletedConversations(dryRun: Bool) -> (sessions: Int, dispatches: Int) {
        let fm = FileManager.default
        let convRoot = conversationsURL
        guard let entries = try? fm.contentsOfDirectory(atPath: convRoot.path) else {
            return (0, 0)
        }
        var convCount = 0
        var itemCount = 0
        let now = Int(Date().timeIntervalSince1970)
        for name in entries.sorted() where name.hasPrefix("conv-") && name.hasSuffix(".json") {
            let file = convRoot.appendingPathComponent(name)
            guard let data = try? Data(contentsOf: file),
                  let convObj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let cid = convObj["conversationId"] as? String,
                  isSafeConversationId(cid) else {
                continue
            }
            let convArchived = (optionalInt(convObj["archivedAt"]) != nil)
            let rawMsgs = (convObj["messages"] as? [[String: Any]]) ?? []
            var linkedTaskIds: [String] = []
            var seenTaskIds = Set<String>()
            for m in rawMsgs {
                if let tid = (m["taskId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !tid.isEmpty, isSafeTaskId(tid), !seenTaskIds.contains(tid) {
                    let tdir = dispatchesURL.appendingPathComponent(tid)
                    if fm.fileExists(atPath: tdir.appendingPathComponent("task.json").path) {
                        seenTaskIds.insert(tid)
                        linkedTaskIds.append(tid)
                    }
                }
            }
            // 先按排序锁定所有未归档关联任务目录，确保与 Python 锁序一致
            var fds: [Int32] = []
            defer { for fd in fds { Darwin.close(fd) } }
            var pendingTasks: [(String, URL, [String: Any])] = []
            var ready = true
            for tid in linkedTaskIds.sorted() {
                let tdir = dispatchesURL.appendingPathComponent(tid)
                guard let fd = lockArchiveDir(tdir) else { ready = false; break }
                fds.append(fd)
                guard let tobj = readTaskForArchive(tdir) else { ready = false; break }
                if optionalInt(tobj["archivedAt"]) != nil { continue }
                guard let st = tobj["status"] as? String, !protectedPruneStatuses.contains(st) else {
                    ready = false
                    break
                }
                pendingTasks.append((tid, tdir, tobj))
            }
            guard ready else { continue }

            // 检查无关联独立消息（或已清理任务的消息）是否均已终结
            var openStandaloneIndices: [Int] = []
            for (idx, m) in rawMsgs.enumerated() {
                let tid = (m["taskId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                if !tid.isEmpty && seenTaskIds.contains(tid) { continue }
                let mArchived = (optionalInt(m["archivedAt"]) != nil) || convArchived
                if mArchived { continue }
                let mst = (m["status"] as? String) ?? "done"
                let mds = (m["deliveryState"] as? String) ?? ""
                if protectedPruneStatuses.contains(mst) || mds == "sending" {
                    ready = false
                    break
                }
                openStandaloneIndices.append(idx)
            }
            guard ready else { continue }
            let totalPending = pendingTasks.count + openStandaloneIndices.count
            guard totalPending > 0 else { continue }
            if dryRun {
                convCount += 1
                itemCount += totalPending
                continue
            }
            var archivedTaskIds = Set<String>()
            var moved = 0
            for (tid, tdir, tobj) in pendingTasks {
                if writeArchive(tdir, tobj, at: now) {
                    archivedTaskIds.insert(tid)
                    moved += 1
                }
            }
            // 释放任务目录锁后再锁对话文件写盘，避免交叉持锁
            for fd in fds { Darwin.close(fd) }
            fds.removeAll()
            if !archivedTaskIds.isEmpty || !openStandaloneIndices.isEmpty {
                if let cfd = lockConversationFile(cid) {
                    defer { Darwin.close(cfd) }
                    if let freshData = try? Data(contentsOf: file),
                       var freshConv = try? JSONSerialization.jsonObject(with: freshData) as? [String: Any],
                       (freshConv["conversationId"] as? String) == cid,
                       var freshMsgs = freshConv["messages"] as? [[String: Any]] {
                        var convDirty = false
                        let freshConvArchived = (optionalInt(freshConv["archivedAt"]) != nil)
                        for idx in freshMsgs.indices {
                            var m = freshMsgs[idx]
                            let tid = (m["taskId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                            if !tid.isEmpty && archivedTaskIds.contains(tid) {
                                m["archivedAt"] = now
                                freshMsgs[idx] = m
                                convDirty = true
                            } else if tid.isEmpty || !seenTaskIds.contains(tid) {
                                let mArchived = (optionalInt(m["archivedAt"]) != nil) || freshConvArchived
                                let mst = (m["status"] as? String) ?? "done"
                                let mds = (m["deliveryState"] as? String) ?? ""
                                if !mArchived && !protectedPruneStatuses.contains(mst) && mds != "sending" {
                                    m["archivedAt"] = now
                                    freshMsgs[idx] = m
                                    convDirty = true
                                    moved += 1
                                }
                            }
                        }
                        if convDirty {
                            freshConv["messages"] = freshMsgs
                            _ = writeConversationAtomic(file, freshConv)
                        }
                    }
                }
            }
            if moved > 0 {
                convCount += 1
                itemCount += moved
            }
        }
        return (convCount, itemCount)
    }

    /// 按规范身份键归档或恢复单个会话组（仅操作 scopeArchived 匹配当前视图、且 groupKey 完全相等的任务；
    /// 归档时跳过进行中任务；绝不按展示名/短 ID 误伤同名不同 ID 或另一侧归档状态的任务）。
    @discardableResult
    static func setGroupArchived(
        groupKey: String,
        groupMode: String,
        archived: Bool,
        scopeArchived: Bool
    ) -> Int {
        guard !groupKey.isEmpty, archived != scopeArchived else { return 0 }
        let normMode = normalizeTaskGroupBy(groupMode)
        if normMode == "conversation", groupKey.hasPrefix("conv:") {
            let cid = String(groupKey.dropFirst("conv:".count))
            return setConversationScopeArchived(conversationId: cid, archived: archived, scopeArchived: scopeArchived)
        }
        let fm = FileManager.default
        guard let subs = try? fm.contentsOfDirectory(at: dispatchesURL, includingPropertiesForKeys: nil, options: .skipsHiddenFiles) else {
            return 0
        }
        var candidates: [URL] = []
        for sub in subs.sorted(by: { $0.path < $1.path }) {
            guard let obj = readTaskForArchive(sub) else { continue }
            let isTaskArchived = (optionalInt(obj["archivedAt"]) != nil)
            guard isTaskArchived == scopeArchived else { continue }
            let key = TaskMonitorGrouping.canonicalGroupKey(fromRawTaskObj: obj, fallbackTaskId: sub.lastPathComponent, mode: normMode)
            if key == groupKey {
                candidates.append(sub)
            }
        }
        let now = Int(Date().timeIntervalSince1970)
        var modified = 0
        for dir in candidates {
            guard let fd = lockArchiveDir(dir) else { continue }
            defer { Darwin.close(fd) }
            guard let obj = readTaskForArchive(dir) else { continue }
            let isTaskArchived = (optionalInt(obj["archivedAt"]) != nil)
            guard isTaskArchived == scopeArchived else { continue }
            let actualKey = TaskMonitorGrouping.canonicalGroupKey(fromRawTaskObj: obj, fallbackTaskId: dir.lastPathComponent, mode: normMode)
            guard actualKey == groupKey else { continue }
            if archived {
                let status = (obj["status"] as? String) ?? ""
                if activeArchiveBlockedStatuses.contains(status) { continue }
            }
            if writeArchive(dir, obj, at: archived ? now : nil) {
                modified += 1
            }
        }
        return modified
    }

    /// 按 conversationId 归档或恢复单条对话在当前归档范围内的非活跃任务与无关联独立消息（原子写盘 + 0600 权限，绝不跨范围误操作）。
    @discardableResult
    static func setConversationScopeArchived(
        conversationId: String,
        archived: Bool,
        scopeArchived: Bool
    ) -> Int {
        guard isSafeConversationId(conversationId), archived != scopeArchived else { return 0 }
        let fm = FileManager.default
        let file = conversationsURL.appendingPathComponent("\(conversationId).json")
        guard let snapData = try? Data(contentsOf: file),
              let snapObj = try? JSONSerialization.jsonObject(with: snapData) as? [String: Any],
              (snapObj["conversationId"] as? String) == conversationId else {
            return 0
        }
        let snapMsgs = (snapObj["messages"] as? [[String: Any]]) ?? []
        var uniqueLinkedTaskIds: [String] = []
        var seen = Set<String>()
        for m in snapMsgs {
            if let tid = (m["taskId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
               !tid.isEmpty, isSafeTaskId(tid), !seen.contains(tid) {
                seen.insert(tid)
                uniqueLinkedTaskIds.append(tid)
            }
        }

        let now = Int(Date().timeIntervalSince1970)
        var modifiedCount = 0
        var existingTaskIds = Set<String>()
        var updatedTaskIds = Set<String>()

        // 先按排序独立加锁更新关联任务，再更新对话文件，彻底避免与 Python 持锁顺序反转
        for tid in uniqueLinkedTaskIds.sorted() {
            let tdir = dispatchesURL.appendingPathComponent(tid)
            let tfile = tdir.appendingPathComponent("task.json")
            guard fm.fileExists(atPath: tfile.path) else { continue }
            existingTaskIds.insert(tid)
            guard let fd = lockArchiveDir(tdir) else { continue }
            defer { Darwin.close(fd) }
            guard let tobj = readTaskForArchive(tdir) else { continue }
            let isTaskArchived = (optionalInt(tobj["archivedAt"]) != nil)
            guard isTaskArchived == scopeArchived else { continue }
            if archived {
                let st = (tobj["status"] as? String) ?? ""
                if activeArchiveBlockedStatuses.contains(st) { continue }
            }
            if writeArchive(tdir, tobj, at: archived ? now : nil) {
                updatedTaskIds.insert(tid)
                modifiedCount += 1
            }
        }

        guard let cfd = lockConversationFile(conversationId) else {
            return modifiedCount
        }
        defer { Darwin.close(cfd) }
        guard let freshData = try? Data(contentsOf: file),
              var freshConv = try? JSONSerialization.jsonObject(with: freshData) as? [String: Any],
              (freshConv["conversationId"] as? String) == conversationId else {
            return modifiedCount
        }
        let convArchived = (optionalInt(freshConv["archivedAt"]) != nil)
        var freshMsgs = (freshConv["messages"] as? [[String: Any]]) ?? []
        var convDirty = false

        if freshMsgs.isEmpty {
            if convArchived == scopeArchived {
                if archived {
                    freshConv["archivedAt"] = now
                } else {
                    freshConv.removeValue(forKey: "archivedAt")
                }
                convDirty = true
                modifiedCount += 1
            }
        } else {
            for idx in freshMsgs.indices {
                var m = freshMsgs[idx]
                let tid = (m["taskId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                if !tid.isEmpty && existingTaskIds.contains(tid) {
                    if updatedTaskIds.contains(tid) {
                        if archived {
                            m["archivedAt"] = now
                        } else {
                            m.removeValue(forKey: "archivedAt")
                        }
                        freshMsgs[idx] = m
                        convDirty = true
                    }
                    continue
                }
                // 无关联独立消息或原任务已清理的孤儿消息：按消息/对话归档状态严格单侧处理
                let mArchived = (optionalInt(m["archivedAt"]) != nil) || convArchived
                guard mArchived == scopeArchived else { continue }
                if archived {
                    let mst = (m["status"] as? String) ?? ""
                    let mds = (m["deliveryState"] as? String) ?? ""
                    if activeArchiveBlockedStatuses.contains(mst) || mds == "sending" { continue }
                    m["archivedAt"] = now
                } else {
                    m.removeValue(forKey: "archivedAt")
                }
                freshMsgs[idx] = m
                convDirty = true
                modifiedCount += 1
            }
            if !archived && convArchived {
                freshConv.removeValue(forKey: "archivedAt")
                convDirty = true
            }
        }

        if convDirty {
            freshConv["messages"] = freshMsgs
            _ = writeConversationAtomic(file, freshConv)
        }
        return modifiedCount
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
                  optionalInt(obj["archivedAt"]) != nil else { continue }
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

// MARK: - 本地脱敏任务工作摘要提取器（与 Python synapse/summary.py 保持一致）

enum TaskSummaryExtractor {
    private static let emptyOnlyWords: Set<String> = [
        "执行", "继续", "完成", "任务", "派单", "消息", "测试", "请执行", "立即执行", "接手",
    ]
    private static let regexLock = NSLock()
    private static var regexCache: [String: NSRegularExpression] = [:]

    private static func compiledRegex(_ pattern: String, options: NSRegularExpression.Options = []) -> NSRegularExpression? {
        let key = "\(options.rawValue)|\(pattern)"
        regexLock.lock()
        if let hit = regexCache[key] {
            regexLock.unlock()
            return hit
        }
        regexLock.unlock()
        guard let re = try? NSRegularExpression(pattern: pattern, options: options) else { return nil }
        regexLock.lock()
        if regexCache.count > 256 { regexCache.removeAll() }
        regexCache[key] = re
        regexLock.unlock()
        return re
    }

    private static func regexReplace(_ text: String, _ pattern: String, _ template: String, options: NSRegularExpression.Options = []) -> String {
        guard let re = compiledRegex(pattern, options: options) else { return text }
        let range = NSRange(text.startIndex..., in: text)
        return re.stringByReplacingMatches(in: text, options: [], range: range, withTemplate: template)
    }

    private static func regexMatch(_ text: String, _ pattern: String, options: NSRegularExpression.Options = []) -> Bool {
        guard let re = compiledRegex(pattern, options: options) else { return false }
        let range = NSRange(text.startIndex..., in: text)
        return re.firstMatch(in: text, options: [], range: range) != nil
    }

    private static func replaceRoundDocPaths(_ text: String) -> String {
        let pattern = "(?:(?:[A-Za-z0-9._-]+/)+)(r\\d+[a-z]?)(?:/([a-z0-9_-]+))?/(?:task|last)\\.md\\b"
        guard let re = compiledRegex(pattern, options: [.caseInsensitive]) else { return text }
        let ns = text as NSString
        let matches = re.matches(in: text, options: [], range: NSRange(location: 0, length: ns.length))
        guard !matches.isEmpty else { return text }
        var out = text
        for m in matches.reversed() {
            guard let fullRange = Range(m.range, in: out),
                  let r1 = Range(m.range(at: 1), in: out) else { continue }
            let rnd = String(out[r1]).uppercased()
            var rep = rnd
            if m.range(at: 2).location != NSNotFound, let r2 = Range(m.range(at: 2), in: out) {
                let sub = String(out[r2]).trimmingCharacters(in: .whitespacesAndNewlines)
                if !sub.isEmpty && sub.lowercased() != "report" && sub.lowercased() != "review" {
                    rep = "\(rnd)(\(sub))"
                }
            }
            out.replaceSubrange(fullRange, with: rep)
        }
        return out
    }

    private static func trimPunct(_ s: String) -> String {
        let punct = CharacterSet(charactersIn: " \t\n\r，,。；;：:·-—")
        return s.trimmingCharacters(in: punct)
    }

    private static func splitSentences(_ text: String) -> [String] {
        let pattern = "(?:[。！？!?；;\\n]+|\\.(?:\\s+|$))"
        guard let re = compiledRegex(pattern, options: []) else {
            return text.components(separatedBy: CharacterSet(charactersIn: "。！？!?；;\n"))
                .map { trimPunct($0) }
                .filter { !$0.isEmpty }
        }
        let ns = text as NSString
        let matches = re.matches(in: text, options: [], range: NSRange(location: 0, length: ns.length))
        var out: [String] = []
        var cursor = 0
        for m in matches {
            if m.range.location > cursor {
                let seg = trimPunct(ns.substring(with: NSRange(location: cursor, length: m.range.location - cursor)))
                if !seg.isEmpty { out.append(seg) }
            }
            cursor = m.range.location + m.range.length
        }
        if cursor < ns.length {
            let tail = trimPunct(ns.substring(with: NSRange(location: cursor, length: ns.length - cursor)))
            if !tail.isEmpty { out.append(tail) }
        }
        return out
    }

    private static func pickConciseClause(_ cleaned: String, maxLen: Int) -> String {
        let rawParts = splitSentences(cleaned)
        if rawParts.isEmpty {
            let flat = trimPunct(regexReplace(cleaned, "\\s+", " "))
            return flat.count > maxLen ? trimPunct(String(flat.prefix(maxLen - 1))) + "…" : flat
        }
        var actionIdx = 0
        if rawParts.count > 1 && (rawParts[0].count <= 6 || rawParts[0].hasPrefix("我是")) {
            let actionPrefixes = ["请", "修复", "核对", "补齐", "实现", "检查", "验证", "整理", "重构", "执行", "给"]
            for (i, seg) in rawParts.enumerated() {
                if actionPrefixes.contains(where: { seg.hasPrefix($0) }) {
                    actionIdx = i
                    break
                }
            }
        }
        var chosen = rawParts[actionIdx]
        if chosen.hasPrefix("请") && chosen.count > 4 {
            chosen = String(chosen.dropFirst())
        }
        let continuations = ["并修复", "并补齐", "并检查", "并验证", "并核对", "并更新", "并确认"]
        let canMergeNext = (actionIdx + 1 < rawParts.count)
            && (chosen.count < 6 || (chosen.count < 10 && actionIdx + 2 < rawParts.count)
                || (chosen.count <= 16 && rawParts[actionIdx + 1].count <= 16
                    && continuations.contains(where: { rawParts[actionIdx + 1].hasPrefix($0) })))
        if canMergeNext {
            let merged = "\(chosen)：\(rawParts[actionIdx + 1])"
            if merged.count <= maxLen + 4 {
                chosen = merged
            }
        }
        if chosen.count > maxLen {
            return trimPunct(String(chosen.prefix(maxLen - 1))) + "…"
        }
        return chosen
    }

    static func extract(
        rawText: String?,
        explicitTitle: String? = nil,
        sessionTitle: String? = nil,
        maxDisplay: Int = 38,
        maxFull: Int = 120
    ) -> (display: String, full: String)? {
        let hasExplicit: Bool
        let source: String
        if let t = explicitTitle?.trimmingCharacters(in: .whitespacesAndNewlines), !t.isEmpty {
            hasExplicit = true
            source = t
        } else if let r = rawText?.trimmingCharacters(in: .whitespacesAndNewlines), !r.isEmpty {
            hasExplicit = false
            source = r
        } else {
            return nil
        }

        let preserveNewlines = !hasExplicit
        var text = source.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
        text = regexReplace(text, "\\[synapse:[0-9a-fA-F]{16,64}\\]\\s*", "")
        text = regexReplace(text, "</?(?:USER_REQUEST|ADDITIONAL_METADATA|SYSTEM_MESSAGE)[^>]*>", "", options: [.caseInsensitive])
        var lines = text.split(separator: "\n", omittingEmptySubsequences: true)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        if lines.first?.lowercased().hasPrefix("# files mentioned by the user") == true {
            lines = lines.dropFirst().filter { !$0.hasPrefix("```") }
        }
        text = lines.joined(separator: preserveNewlines ? "\n" : " ")

        // 1. 敏感凭据与隐私脱敏
        let sensitivePatterns: [(String, NSRegularExpression.Options)] = [
            ("-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\\s\\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----", []),
            ("\\b(?:FS|AWS|OPENAI|ANTHROPIC|GEMINI|GITHUB)_[A-Z0-9_]+\\s*=\\s*[^\\s,;，；]+", []),
            ("\\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|pwd|token|secret)\\s*[:=]\\s*['\"]?[^\\s,;，；'\"）)】]{4,}['\"]?", [.caseInsensitive]),
            ("(?:使用\\s*)?\\bBearer\\s+[A-Za-z0-9._~+/=-]{8,}\\b", [.caseInsensitive]),
            ("\\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|glpat|xox[baprs]|apik)[-_]?[A-Za-z0-9_:-]{12,}\\b", []),
            ("\\bAKIA[0-9A-Z]{16}\\b", []),
            ("(?:账号|邮箱|email)?\\s*[:：]?\\s*(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}(?![A-Za-z0-9.-])", [.caseInsensitive]),
            ("(?:手机|手机号|电话|tel|phone)?\\s*[:：]?\\s*(?:(?<!\\d)\\+\\d{1,3}[\\s.-]?(?:\\(\\d{2,4}\\)[\\s.-]?\\d{3,4}[\\s.-]?\\d{4}|\\d{2,4}[\\s.-]\\d{3,4}[\\s.-]\\d{4}|1[3-9]\\d[\\s.-]?\\d{4}[\\s.-]?\\d{4})(?!\\d)|(?<!\\d)\\(\\d{3}\\)[\\s.-]?\\d{3}[\\s.-]?\\d{4}(?!\\d)|(?<!\\d)\\d{3}[\\s.-]\\d{3}[\\s.-]\\d{4}(?!\\d)|(?<!\\d)1[3-9]\\d{9}(?!\\d))", [.caseInsensitive]),
        ]
        for (pat, opts) in sensitivePatterns {
            text = regexReplace(text, pat, "", options: opts)
        }

        // 2. 剔除链接、临时截图/剪贴板名、路径与长哈希 ID
        text = regexReplace(text, "\\[([^\\]]{1,80})\\]\\((?:file|https?)://[^)]+\\)", "$1")
        text = regexReplace(text, "\\b(?:https?|file)://[^\\s<>\"'）)】]+", "", options: [.caseInsensitive])
        text = regexReplace(text, "(?:/private)?(?:/var/folders|/tmp)/[^\\s,，。；;）)】]+|\\bcodex-clipboard-[^\\s,，。；;）)】]+|\\bmedia_\\d+_[0-9a-f]+\\.[a-z0-9]+\\b", "", options: [.caseInsensitive])
        text = replaceRoundDocPaths(text)
        text = regexReplace(text, "(?:~|/Users|/Applications|/System|/Library|/opt|/usr|/etc|/var|/tmp)/[^\\s,，。；;）)】]+|(?<![A-Za-z0-9._/-])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\\.[A-Za-z0-9]{1,10}(?![A-Za-z0-9._-])|\\b(?:tmp|docs|tests|synapse|native|scripts|skills|knowledge|workbench)/[^\\s,，。；;）)】]+", "")
        text = regexReplace(text, "\\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\\b", "", options: [.caseInsensitive])
        text = regexReplace(text, "(?<![0-9a-fA-F])[0-9a-fA-F]{16,64}(?![0-9a-fA-F])", "")
        text = regexReplace(text, "(?:原任务|原派单|派单|任务)\\s*#?[0-9a-fA-F]{8}(?![0-9a-fA-F])(?:继续)?[。，,\\s]*", "")
        text = regexReplace(text, "[（(]\\s*PID\\s*\\d+[^）)]*[）)]|\\bPID\\s*\\d+\\b", "", options: [.caseInsensitive])
        text = regexReplace(text, "\\b(?:main|master|HEAD)@[0-9a-f]{6,12}\\b", "", options: [.caseInsensitive])
        text = regexReplace(text, "`+", "")
        text = regexReplace(text, "^\\s*#+\\s*", "", options: preserveNewlines ? [.anchorsMatchLines] : [])

        // 3. 清理派单套话
        let boilerplates: [(String, NSRegularExpression.Options, Int)] = [
            ("^\\s*【\\s*(?:Synapse\\s*派单|Synapse\\s*全量回归派单|Synapse\\s*回传)\\s*】\\s*", [.caseInsensitive], 1),
            ("^\\s*用户指定由本会话", [], 1),
            ("(?:[，,。；;\\s]+)?(?:请现在完整读取并|请立即|立即|最后|再)?(?:读取并)?执行\\s+R\\d+[A-Z]?(?:\\([a-z0-9_-]+\\))?(?=[，,。；;\\s]|$)", [.caseInsensitive], 12),
            ("(?:[，,。；;\\s]+)?(?:只在最后回复|仅在本会话回复[^，。；;]*|不要切窗|全程不切窗|不提交推送|不提交、不推送[^，。；;]*|不安装重启|不改全局配置|Do not run commands\\.?)", [.caseInsensitive], 1),
            ("^\\s*(?:Reply with exactly:|请仅回复[:：])\\s*", [.caseInsensitive], 1),
        ]
        var candidate = text
        for (pat, opts, minKeep) in boilerplates {
            let nxt = trimPunct(regexReplace(candidate, pat, "", options: opts))
            if nxt.count >= minKeep && regexMatch(nxt, "[\\u4e00-\\u9fffA-Za-z]") && !emptyOnlyWords.contains(nxt) {
                candidate = nxt
            }
        }
        text = candidate

        // 4. 去掉与会话名重复的片段（兼容空格差异）
        if let st = sessionTitle {
            let compactSt = st.components(separatedBy: .whitespacesAndNewlines).joined()
            if compactSt.count >= 3 {
                let spaced = compactSt.map { NSRegularExpression.escapedPattern(for: String($0)) }.joined(separator: "\\s*")
                let nxt = trimPunct(regexReplace(text, spaced, "", options: [.caseInsensitive]))
                if !nxt.isEmpty && !emptyOnlyWords.contains(nxt) {
                    text = nxt
                }
            }
        }

        // 5. 清理脱敏后空括号与多余空白
        text = regexReplace(text, "[（(]\\s*[，,、；;：:\\s]*[）)]", "")
        if preserveNewlines {
            let cleanedLines: [String] = text.split(separator: "\n", omittingEmptySubsequences: true).compactMap { seg in
                var ln = regexReplace(String(seg), "[ \\t]+", " ")
                ln = regexReplace(ln, "([，,。；;])\\s*([，,。；;])+", "$1")
                ln = regexReplace(ln, "\\s+([，,。；;：:])", "$1")
                ln = trimPunct(ln)
                return ln.isEmpty ? nil : ln
            }
            text = cleanedLines.joined(separator: "\n")
        } else {
            text = regexReplace(text, "\\s+", " ")
            text = regexReplace(text, "([，,。；;])\\s*([，,。；;])+", "$1")
            text = regexReplace(text, "\\s+([，,。；;：:])", "$1")
            text = trimPunct(text)
        }

        guard !text.isEmpty,
              !emptyOnlyWords.contains(text),
              regexMatch(text, "[\\u4e00-\\u9fffA-Za-z]") else {
            return nil
        }

        let full: String
        if hasExplicit {
            if text.count > maxFull {
                full = trimPunct(String(text.prefix(maxFull))) + "…"
            } else {
                full = text
            }
        } else {
            // 自动摘要绝不把完整多句正文原样暴露为 summaryFull，仅截取核心工作要点
            let autoFullCap = min(maxFull, 80)
            full = pickConciseClause(text, maxLen: autoFullCap)
            guard !full.isEmpty, !emptyOnlyWords.contains(full) else { return nil }
        }

        let display = pickConciseClause(full, maxLen: maxDisplay)
        guard !display.isEmpty, !emptyOnlyWords.contains(display) else { return nil }
        return (display, full)
    }

    /// 对长文指令、安全摘要或只读结果执行敏感凭据与隐私脱敏（保留正文结构与换行，绝不泄露密钥/令牌/密码/连接串凭据/邮箱/电话/证件号）
    static func redactSensitive(_ text: String) -> String {
        guard !text.isEmpty else { return "" }
        var out = text
        let redactRules: [(pattern: String, template: String, options: NSRegularExpression.Options)] = [
            ("-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\\s\\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----", "[REDACTED]", []),
            ("\\b(?:FS|AWS|OPENAI|ANTHROPIC|GEMINI|GITHUB|GITLAB|SECRET|TOKEN)_[A-Z0-9_]+\\s*=\\s*[^\\s,;，；]+", "[REDACTED]", []),
            ("\\bAuthorization\\s*[:=]\\s*(?:Bearer|Basic|Token)\\s+[^\\s,;，；'\"）)】]+", "[REDACTED]", [.caseInsensitive]),
            ("\\b(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|pwd|token|secret|cookie|set-cookie|x-api-key)\\s*[:=]\\s*['\"]?[^\\s,;，；'\"）)】]{4,}['\"]?", "[REDACTED]", [.caseInsensitive]),
            ("\\b(?:Bearer|Basic)\\s+[A-Za-z0-9._~+/=-]{8,}\\b", "[REDACTED]", [.caseInsensitive]),
            ("\\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|glpat|xox[baprs]|apik)[-_:]?[A-Za-z0-9_:-]{12,}\\b", "[REDACTED]", []),
            ("\\bAKIA[0-9A-Z]{16}\\b", "[REDACTED]", []),
            ("((?:postgres(?:ql)?|mysql|mongodb(?:\\+srv)?|redis|amqp|https?)://)[^/\\s:@]+:[^/\\s@]+@", "$1[REDACTED]@", [.caseInsensitive]),
            ("(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}(?![A-Za-z0-9.-])", "[REDACTED]", [.caseInsensitive]),
            ("(?<![A-Za-z0-9])\\+\\d{1,3}[\\s.-]?(?:\\(\\d{2,4}\\)[\\s.-]?\\d{3,4}[\\s.-]?\\d{4}|\\d{2,4}[\\s.-]\\d{3,4}[\\s.-]\\d{4}|1[3-9]\\d[\\s.-]?\\d{4}[\\s.-]?\\d{4})(?![A-Za-z0-9])", "[REDACTED]", []),
            ("(?<![A-Za-z0-9])\\(\\d{3}\\)[\\s.-]?\\d{3}[\\s.-]?\\d{4}(?![A-Za-z0-9])", "[REDACTED]", []),
            ("(?<![A-Za-z0-9])\\d{3}[\\s.-]\\d{3}[\\s.-]\\d{4}(?![A-Za-z0-9])", "[REDACTED]", []),
            ("(?<![A-Za-z0-9])1[3-9]\\d{9}(?![A-Za-z0-9])", "[REDACTED]", []),
            ("(?<![A-Za-z0-9])[1-9]\\d{5}(?:19|20)\\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\\d|3[01])\\d{3}[\\dXx](?![A-Za-z0-9])", "[REDACTED]", []),
        ]
        for rule in redactRules {
            out = regexReplace(out, rule.pattern, rule.template, options: rule.options)
        }
        return out
    }

    static func sha256Hex(_ text: String) -> String {
        let digest = SHA256.hash(data: Data(text.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }
}

// MARK: - 读取 ~/.agent-synapse/dispatches 近期跨 Agent 派单记录

struct ConversationParticipant: Equatable {
    let agent: String
    let session: String
}

struct ConversationMessageRecord {
    let messageId: String
    let conversationId: String
    let replyToMessageId: String?
    let kind: String
    let taskId: String?
    let fromAgent: String
    let fromSession: String
    let toAgent: String
    let toSession: String
    let createdAt: Int
    let updatedAt: Int
    let summary: String
    let summaryFull: String
    let status: String
    let deliveryState: String
    let receiptVerified: Bool
    let receiptDetail: String
    let wakeChannel: String
    let archivedAt: Int?
    let alertRevision: String

    init(
        messageId: String,
        conversationId: String,
        replyToMessageId: String? = nil,
        kind: String,
        taskId: String? = nil,
        fromAgent: String,
        fromSession: String,
        toAgent: String,
        toSession: String,
        createdAt: Int,
        updatedAt: Int,
        summary: String,
        summaryFull: String,
        status: String,
        deliveryState: String,
        receiptVerified: Bool,
        receiptDetail: String,
        wakeChannel: String,
        archivedAt: Int? = nil,
        alertRevision: String = ""
    ) {
        self.messageId = messageId
        self.conversationId = conversationId
        self.replyToMessageId = replyToMessageId
        self.kind = kind
        self.taskId = taskId
        self.fromAgent = fromAgent
        self.fromSession = fromSession
        self.toAgent = toAgent
        self.toSession = toSession
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.summary = summary
        self.summaryFull = summaryFull
        self.status = status
        self.deliveryState = deliveryState
        self.receiptVerified = receiptVerified
        self.receiptDetail = receiptDetail
        self.wakeChannel = wakeChannel
        self.archivedAt = archivedAt
        self.alertRevision = alertRevision
    }
}

struct ConversationRecord {
    let conversationId: String
    let topic: String
    let createdAt: Int
    let updatedAt: Int
    let participants: [ConversationParticipant]
    let messages: [ConversationMessageRecord]
    let archivedAt: Int?

    init(
        conversationId: String,
        topic: String,
        createdAt: Int,
        updatedAt: Int,
        participants: [ConversationParticipant],
        messages: [ConversationMessageRecord],
        archivedAt: Int? = nil
    ) {
        self.conversationId = conversationId
        self.topic = topic
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.participants = participants
        self.messages = messages
        self.archivedAt = archivedAt
    }

    static func loadAll(limit: Int = 100) -> [ConversationRecord] {
        let dir = SynapseConfigStore.conversationsURL.path
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return [] }
        var out: [ConversationRecord] = []
        for name in entries where name.hasPrefix("conv-") && name.hasSuffix(".json") {
            let file = (dir as NSString).appendingPathComponent(name)
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let cid = obj["conversationId"] as? String, !cid.isEmpty else {
                continue
            }
            let rawParts = obj["participants"] as? [[String: Any]] ?? []
            let parts = rawParts.compactMap { p -> ConversationParticipant? in
                guard let a = p["agent"] as? String, !a.isEmpty else { return nil }
                return ConversationParticipant(agent: a, session: (p["session"] as? String) ?? "")
            }
            let rawMsgs = obj["messages"] as? [[String: Any]] ?? []
            let msgs = rawMsgs.compactMap { m -> ConversationMessageRecord? in
                guard let mid = m["messageId"] as? String, !mid.isEmpty else { return nil }
                return ConversationMessageRecord(
                    messageId: mid,
                    conversationId: (m["conversationId"] as? String) ?? cid,
                    replyToMessageId: m["replyToMessageId"] as? String,
                    kind: (m["kind"] as? String) ?? "message",
                    taskId: m["taskId"] as? String,
                    fromAgent: (m["fromAgent"] as? String) ?? "",
                    fromSession: (m["fromSession"] as? String) ?? "",
                    toAgent: (m["toAgent"] as? String) ?? "",
                    toSession: (m["toSession"] as? String) ?? "",
                    createdAt: SynapseConfigStore.optionalInt(m["createdAt"]) ?? 0,
                    updatedAt: SynapseConfigStore.optionalInt(m["updatedAt"]) ?? 0,
                    summary: (m["summary"] as? String) ?? "",
                    summaryFull: (m["summaryFull"] as? String) ?? ((m["summary"] as? String) ?? ""),
                    status: (m["status"] as? String) ?? "pending",
                    deliveryState: (m["deliveryState"] as? String) ?? "pending",
                    receiptVerified: (m["receiptVerified"] as? Bool) ?? false,
                    receiptDetail: (m["receiptDetail"] as? String) ?? "",
                    wakeChannel: (m["wakeChannel"] as? String) ?? "",
                    archivedAt: SynapseConfigStore.optionalInt(m["archivedAt"]),
                    alertRevision: MonitorAlert.revision(of: m)
                )
            }
            out.append(ConversationRecord(
                conversationId: cid,
                topic: (obj["topic"] as? String) ?? "",
                createdAt: SynapseConfigStore.optionalInt(obj["createdAt"]) ?? 0,
                updatedAt: SynapseConfigStore.optionalInt(obj["updatedAt"]) ?? 0,
                participants: parts,
                messages: msgs,
                archivedAt: SynapseConfigStore.optionalInt(obj["archivedAt"])
            ))
        }
        let sorted = out.sorted { $0.updatedAt > $1.updatedAt }
        if limit <= 0 || limit == Int.max || sorted.count <= limit {
            return sorted
        }
        return Array(sorted.prefix(limit))
    }
}

// MARK: - 统一任务监控台分组身份、去重计数与归档切分

enum TaskStatusFilter: String, CaseIterable {
    case all
    case active
    case attention
}

/// 同一任务在不同分组、不同消息里共用一次提醒。只对本次异常签收，
/// 排除普通更新时间、归档、标题、回读轮询等不改变异常的字段。
struct MonitorAlert: Hashable {
    let key: String
    let revision: String

    private static let fields = [
        "createdAt", "status", "event", "deliveryState", "receiptVerified", "receiptDetail",
        "issue", "error", "detail", "wakeIssue", "executionIssue", "recoveryState", "recoveryReason",
        "submitObserved", "autoResendAllowed", "lastInFlightAttemptId", "sendAttemptedAt", "executionCompletedAt",
    ]

    static func revision(of record: [String: Any]) -> String {
        // 数据来自已反序列化的 JSON。按固定字段顺序取值，原始错误文本不随已读标记落盘。
        let values: [Any] = fields.map { record[$0] ?? NSNull() }
        guard let data = try? JSONSerialization.data(withJSONObject: values, options: .sortedKeys) else { return "" }
        return Data(SHA256.hash(data: data)).base64EncodedString()
    }
}

/// 只有用户主动标记时才写监控台自己的文件，绝不改动工作进程正在使用的任务和对话。
struct MonitorReadState {
    private var versions: [String: String] = [:]
    private static var url: URL { SynapseConfigStore.homeDirURL.appendingPathComponent("monitor-read.json") }

    static func load() -> Self {
        guard let data = try? Data(contentsOf: url),
              let values = try? JSONDecoder().decode([String: String].self, from: data) else { return Self() }
        return Self(versions: values)
    }

    func isRead(_ alert: MonitorAlert?) -> Bool {
        guard let alert else { return false }
        return versions[alert.key] == alert.revision
    }

    func needsAttention(_ alert: MonitorAlert?) -> Bool {
        alert != nil && !isRead(alert)
    }

    mutating func setRead(_ read: Bool, for alerts: Set<MonitorAlert>) throws {
        guard !alerts.isEmpty else { return }
        var next = versions
        for alert in alerts {
            if read {
                next[alert.key] = alert.revision
            } else if next[alert.key] == alert.revision {
                next.removeValue(forKey: alert.key)
            }
        }
        guard next != versions else { return }
        try JSONEncoder().encode(next).write(to: Self.url, options: .atomic)
        versions = next
    }
}

struct TaskMonitorScopeCounts: Equatable {
    let openGroupCount: Int
    let archivedGroupCount: Int
    let openItemCount: Int
    let archivedItemCount: Int
    let activeCount: Int       // 当前分组维度下未归档总运行中任务/消息数
    let attentionCount: Int    // 当前分组维度下未归档总需关注任务/消息数
}

struct ConversationScopedGroup {
    let conversation: ConversationRecord
    let groupKey: String                           // "conv:\(conversation.conversationId)"
    let messages: [ConversationMessageRecord]      // 已按当前归档范围切分，绝不同时出现在未归档与已归档两页；按最新在前排序
    let linkedTasksByMessageId: [String: DispatchTaskSummary]
    let activeCount: Int
    let attentionCount: Int
    let latestUpdatedAt: Int
    let isArchivedScope: Bool
}

enum TaskMonitorGrouping {
    private static let activeStatuses: Set<String> = [
        "prepared", "waiting_target", "starting", "watching", "working", "sending", "barrier_waiting",
    ]
    private static let attentionStatuses: Set<String> = [
        "error", "watch_failed", "launch_failed", "not_queued", "paused",
        "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
        "unsubmitted_residue", "write_unverified", "residue_readonly", "submitted_unconfirmed",
        "route_blocked", "interrupted", "needs_input", "unknown", "unconfirmed",
    ]
    private static let attentionDeliveryStates: Set<String> = [
        "deferred", "rejected", "submitted_unconfirmed", "unsubmitted_residue", "error",
    ]
    private static let attentionRecoveryStates: Set<String> = [
        "manual_required", "deferred_retryable", "deferred_manual",
        "unsubmitted_residue_readonly", "unconfirmed_readonly",
        "needs_watch_recovery", "launch_retry_pending", "awaiting_receipt",
        "pending_delivery", "recheck_ready",
    ]

    private static func buildCanonicalGroupKey(
        taskId: String,
        isProtocolCLI: Bool,
        callerAgent: String,
        callerSession: String,
        targetAgent: String,
        targetSession: String,
        conversationId: String?,
        mode: String
    ) -> String {
        let normMode = SynapseConfigStore.normalizeTaskGroupBy(mode)
        switch normMode {
        case "caller":
            let cs = callerSession.trimmingCharacters(in: .whitespacesAndNewlines)
            return cs.isEmpty ? "caller:\(callerAgent):local" : "caller:\(callerAgent):\(cs)"
        case "conversation":
            let cid = (conversationId ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return cid.isEmpty ? "unlinked:\(taskId)" : "conv:\(cid)"
        default:
            let ts = targetSession.trimmingCharacters(in: .whitespacesAndNewlines)
            if isProtocolCLI {
                return ts.isEmpty ? "one-shot:\(targetAgent):\(taskId)" : "cli:\(targetAgent):\(ts)"
            }
            return ts.isEmpty ? "one-shot-app:\(targetAgent):\(taskId)" : "target:\(targetAgent):\(ts)"
        }
    }

    static func canonicalGroupKey(fromRawTaskObj obj: [String: Any], fallbackTaskId: String, mode: String) -> String {
        let rawTask = (obj["task"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let tid = (rawTask?.isEmpty == false) ? rawTask! : fallbackTaskId
        let taskMode = (obj["mode"] as? String) ?? "desktop"
        let transport = obj["transport"] as? String
        let isProto = (taskMode == "protocol" || transport == "cli" || transport == "acp" || transport == "acpx")
        let callerAgent = (obj["callerAgent"] as? String) ?? "cli"
        let callerSession = (obj["callerSession"] as? String) ?? ""
        let targetAgent = (obj["targetAgent"] as? String) ?? ""
        let targetSession = (obj["targetSession"] as? String) ?? ""
        let convId = obj["conversationId"] as? String
        return buildCanonicalGroupKey(
            taskId: tid,
            isProtocolCLI: isProto,
            callerAgent: callerAgent,
            callerSession: callerSession,
            targetAgent: targetAgent,
            targetSession: targetSession,
            conversationId: convId,
            mode: mode
        )
    }

    /// 统一规范身份键（分组、计数、搜索、归档/恢复唯一权威来源）：
    /// - target:
    ///   - 协议 CLI（isProtocolCLI）：targetSession 为空 -> "one-shot:\(targetAgent):\(task)"；否则 "cli:\(targetAgent):\(targetSession)"
    ///   - 桌面/App：targetSession 为空 -> "one-shot-app:\(targetAgent):\(task)"；否则 "target:\(targetAgent):\(targetSession)"
    /// - caller:
    ///   - callerSession 为空 -> "caller:\(callerAgent):local"；否则 "caller:\(callerAgent):\(callerSession)"
    /// - conversation:
    ///   - conversationId 非空 -> "conv:\(conversationId)"；否则 "unlinked:\(task)"
    static func canonicalGroupKey(for task: DispatchTaskSummary, mode: String) -> String {
        buildCanonicalGroupKey(
            taskId: task.task,
            isProtocolCLI: task.isProtocolCLI,
            callerAgent: task.callerAgent,
            callerSession: task.callerSession,
            targetAgent: task.targetAgent,
            targetSession: task.targetSession,
            conversationId: task.conversationId,
            mode: mode
        )
    }

    /// 判断任务是否属于「需关注」（失败/中断/阻塞/退避/需人工处理/进程异常退出等）
    static func needsAttention(_ task: DispatchTaskSummary) -> Bool {
        if task.isWarning { return true }
        if attentionStatuses.contains(task.status) { return true }
        if let ev = task.event, ["error", "interrupted", "needs_input"].contains(ev), task.status != "cancelled" {
            return true
        }
        if let ds = task.deliveryState, attentionDeliveryStates.contains(ds), task.receiptVerified != true {
            return true
        }
        if (task.status == "woken" || task.status == "queued") && task.receiptVerified == false {
            return true
        }
        if let rs = task.recoveryState, attentionRecoveryStates.contains(rs) {
            return true
        }
        return false
    }

    static func alert(for task: DispatchTaskSummary) -> MonitorAlert? {
        guard needsAttention(task) else { return nil }
        let process = task.isProcessPaused ? "paused" : (task.isProcessExited ? "exited" : "")
        return MonitorAlert(key: "task:\(task.task)", revision: "\(task.alertRevision):\(task.status):\(process)")
    }

    static func alert(for msg: ConversationMessageRecord, linked: DispatchTaskSummary?) -> MonitorAlert? {
        if let task = linked { return alert(for: task) }
        let deliveryIssue = attentionDeliveryStates.contains(msg.deliveryState)
            || ["failed", "unconfirmed"].contains(msg.deliveryState)
        guard attentionStatuses.contains(msg.status) || ["failed", "cancelled"].contains(msg.status)
                || (!msg.receiptVerified && (deliveryIssue || msg.status == "woken" || msg.status == "queued"))
        else { return nil }
        return MonitorAlert(key: "msg:\(msg.conversationId):\(msg.messageId)", revision: "\(msg.alertRevision):\(msg.status)")
    }

    static func isStandaloneMessageActive(_ msg: ConversationMessageRecord) -> Bool {
        activeStatuses.contains(msg.status) || msg.status == "pending" || msg.deliveryState == "sending"
    }

    /// 判断对话消息是否属于指定归档范围（与任务归档状态联动，保证同一条消息严格只属于未归档或已归档之一，绝不同时铺在两页）
    static func isMessageArchived(
        _ msg: ConversationMessageRecord,
        conversation: ConversationRecord,
        taskById: [String: DispatchTaskSummary]
    ) -> Bool {
        if let tid = msg.taskId?.trimmingCharacters(in: .whitespacesAndNewlines),
           !tid.isEmpty,
           let linked = taskById[tid] {
            return linked.isSynapseArchived
        }
        if msg.archivedAt != nil { return true }
        if conversation.archivedAt != nil { return true }
        return false
    }

    /// 按归档范围切分对话列表（按 latestUpdatedAt 降序，组内消息按最新在前降序）
    static func scopedConversations(
        conversations: [ConversationRecord],
        tasks: [DispatchTaskSummary],
        archived: Bool,
        read: MonitorReadState = .init()
    ) -> [ConversationScopedGroup] {
        var taskById: [String: DispatchTaskSummary] = [:]
        taskById.reserveCapacity(tasks.count)
        for t in tasks {
            if let existing = taskById[t.task] {
                if t.updatedAt >= existing.updatedAt {
                    taskById[t.task] = t
                }
            } else {
                taskById[t.task] = t
            }
        }

        var groups: [ConversationScopedGroup] = []
        groups.reserveCapacity(conversations.count)
        var seenConvIds = Set<String>()
        for conv in conversations {
            guard !conv.conversationId.isEmpty, !seenConvIds.contains(conv.conversationId) else { continue }
            seenConvIds.insert(conv.conversationId)

            if conv.messages.isEmpty {
                guard (conv.archivedAt != nil) == archived else { continue }
                groups.append(ConversationScopedGroup(
                    conversation: conv,
                    groupKey: "conv:\(conv.conversationId)",
                    messages: [],
                    linkedTasksByMessageId: [:],
                    activeCount: 0,
                    attentionCount: 0,
                    latestUpdatedAt: max(conv.updatedAt, conv.createdAt),
                    isArchivedScope: archived
                ))
                continue
            }

            let scopedMsgs = conv.messages.filter { msg in
                isMessageArchived(msg, conversation: conv, taskById: taskById) == archived
            }
            guard !scopedMsgs.isEmpty else { continue }

            let sortedMsgs = scopedMsgs.sorted { a, b in
                if a.updatedAt != b.updatedAt { return a.updatedAt > b.updatedAt }
                if a.createdAt != b.createdAt { return a.createdAt > b.createdAt }
                return a.messageId > b.messageId
            }

            var linkedMap: [String: DispatchTaskSummary] = [:]
            var activeCount = 0
            var attentionCount = 0
            var latestTs = 0
            for m in sortedMsgs {
                if let tid = m.taskId?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !tid.isEmpty,
                   let linked = taskById[tid] {
                    linkedMap[m.messageId] = linked
                    if linked.isActive { activeCount += 1 }
                    latestTs = max(latestTs, linked.updatedAt)
                } else {
                    if isStandaloneMessageActive(m) { activeCount += 1 }
                }
                if read.needsAttention(alert(for: m, linked: linkedMap[m.messageId])) { attentionCount += 1 }
                latestTs = max(latestTs, max(m.updatedAt, m.createdAt))
            }

            groups.append(ConversationScopedGroup(
                conversation: conv,
                groupKey: "conv:\(conv.conversationId)",
                messages: sortedMsgs,
                linkedTasksByMessageId: linkedMap,
                activeCount: activeCount,
                attentionCount: attentionCount,
                latestUpdatedAt: latestTs,
                isArchivedScope: archived
            ))
        }

        return groups.sorted { a, b in
            if a.latestUpdatedAt != b.latestUpdatedAt { return a.latestUpdatedAt > b.latestUpdatedAt }
            if a.conversation.updatedAt != b.conversation.updatedAt { return a.conversation.updatedAt > b.conversation.updatedAt }
            return a.conversation.conversationId < b.conversation.conversationId
        }
    }

    /// 顶部未归档/已归档唯一会话数（或对话数）及条数统计：不受搜索、折叠、最近 3 条、分页或状态筛选干扰
    static func scopeCounts(
        tasks: [DispatchTaskSummary],
        conversations: [ConversationRecord],
        mode: String,
        read: MonitorReadState = .init()
    ) -> TaskMonitorScopeCounts {
        let normMode = SynapseConfigStore.normalizeTaskGroupBy(mode)
        if normMode == "conversation" {
            let openGroups = scopedConversations(conversations: conversations, tasks: tasks, archived: false, read: read)
            let archGroups = scopedConversations(conversations: conversations, tasks: tasks, archived: true, read: read)
            return TaskMonitorScopeCounts(
                openGroupCount: openGroups.count,
                archivedGroupCount: archGroups.count,
                openItemCount: openGroups.reduce(0) { $0 + $1.messages.count },
                archivedItemCount: archGroups.reduce(0) { $0 + $1.messages.count },
                activeCount: openGroups.reduce(0) { $0 + $1.activeCount },
                attentionCount: openGroups.reduce(0) { $0 + $1.attentionCount }
            )
        }

        var openKeys = Set<String>()
        var archKeys = Set<String>()
        var openItems = 0
        var archItems = 0
        var activeCount = 0
        var attentionCount = 0
        for t in tasks {
            let key = canonicalGroupKey(for: t, mode: normMode)
            if t.isSynapseArchived {
                archKeys.insert(key)
                archItems += 1
            } else {
                openKeys.insert(key)
                openItems += 1
                if t.isActive { activeCount += 1 }
                if read.needsAttention(alert(for: t)) { attentionCount += 1 }
            }
        }
        return TaskMonitorScopeCounts(
            openGroupCount: openKeys.count,
            archivedGroupCount: archKeys.count,
            openItemCount: openItems,
            archivedItemCount: archItems,
            activeCount: activeCount,
            attentionCount: attentionCount
        )
    }
}

struct DispatchTaskSummary {
    let task: String
    let mode: String
    let transport: String?
    let callerAgent: String
    let callerSession: String
    let callerTitle: String?
    let targetAgent: String
    let targetSession: String
    var sessionTitle: String?
    let isArchived: Bool
    let synapseArchivedAt: Int?
    let status: String
    let event: String?
    var deliveryState: String? = nil
    var receiptVerified: Bool? = nil
    var recoveryState: String? = nil
    var recoveryReason: String? = nil
    var recoveryAction: String? = nil
    var recoveredAt: Int? = nil
    var workerActive: Bool = false
    var workerPid: Int32? = nil
    var isProcessPaused: Bool = false
    var isProcessExited: Bool = false
    var conversationId: String? = nil
    var messageId: String? = nil
    var replyToMessageId: String? = nil
    let updatedAt: Int
    let groupId: String?
    let wakeMode: String?
    let cwd: String?
    let promptPreview: String?
    var workSummary: String? = nil
    var workSummaryFull: String? = nil
    let resultFilePath: String?
    var receiptDetail: String? = nil
    var submitObserved: Bool? = nil
    var autoResendAllowed: Bool? = nil
    var alertRevision: String = ""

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
        // 过滤 Codex 粘贴图片时写入的临时剪贴板文件名或系统临时路径，避免把文件名当成会话标题
        let lower = singleLine.lowercased()
        if lower.hasPrefix("codex-clipboard-")
            || lower.hasPrefix("/var/folders/")
            || lower.hasPrefix("/private/var/folders/")
            || lower.hasPrefix("/tmp/codex-clipboard-") {
            return nil
        }
        return singleLine.count > maxLen ? String(singleLine.prefix(maxLen)) + "…" : singleLine
    }

    static func invalidateSessionMetaCache(clearAnchorCache: Bool = false) {
        cacheLock.lock()
        sessionMetaCache.removeAll()
        codexIndexCache = nil
        if clearAnchorCache {
            anchorSummaryCache.removeAll()
            anchorBodyCache.removeAll()
        }
        cacheLock.unlock()
    }

    private enum SessionTitleLookup {
        case found(title: String, archived: Bool, partial: Bool = false)
        case unnamed(archived: Bool, rowFound: Bool = false)
        case transientError
    }

    private enum CodexIndexLoadResult {
        case missing
        case transientEmpty
        case loaded([String: String])
    }

    private static var lastKnownGoodSessionMeta: [String: (title: String, archived: Bool)] = [:]
    private static var codexIndexCache: (path: String, mtime: TimeInterval, size: UInt64, titles: [String: String])? = nil
    private static var canonicalRootCache: [String: String] = [:]

    private static func fileStatSignature(_ path: String) -> String {
        var st = stat()
        guard stat(path, &st) == 0 else { return "missing" }
        return "\(st.st_mtimespec.tv_sec).\(st.st_mtimespec.tv_nsec):\(st.st_size)"
    }

    private static func sqliteDbSignature(_ dbPath: String) -> String {
        return "\(fileStatSignature(dbPath))|\(fileStatSignature(dbPath + "-wal"))"
    }

    /// 零拷贝流式按行读取文本文件（C getline）：避免把十几 MB 的 transcript_full.jsonl 整文件读入 Swift String + replacingOccurrences。
    /// visitor 返回 false 可提前终止扫描；文件不可读返回 false。
    @discardableResult
    private static func streamFileLines(
        _ path: String,
        _ visitor: (_ lineNumber: Int, _ ptr: UnsafePointer<CChar>, _ len: Int) -> Bool
    ) -> Bool {
        guard let fp = fopen(path, "rb") else { return false }
        defer { fclose(fp) }
        var lineBuf: UnsafeMutablePointer<CChar>? = nil
        var cap: Int = 0
        defer { if let b = lineBuf { free(b) } }
        var lineNum = 0
        while true {
            let n = getline(&lineBuf, &cap, fp)
            if n < 0 { break }
            lineNum += 1
            guard let ptr = lineBuf else { continue }
            var trimmedLen = n
            while trimmedLen > 0 {
                let c = ptr[trimmedLen - 1]
                if c == 10 || c == 13 { // \n or \r
                    trimmedLen -= 1
                } else {
                    break
                }
            }
            ptr[trimmedLen] = 0
            if !visitor(lineNum, ptr, trimmedLen) {
                break
            }
        }
        return true
    }

    private static func canonicalPath(_ path: String) -> String {
        URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
            .resolvingSymlinksInPath()
            .standardizedFileURL
            .path
    }

    private static func splitJSONLLines(_ content: String) -> [String] {
        content
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .split(separator: "\n", omittingEmptySubsequences: false)
            .map(String.init)
    }

    /// 仅剥离一对协议换行（按 Unicode 标量操作，避免 Swift 把 "\r\n" 当单个 Character 导致误吞正文首尾字符）
    private static func stripOneWrappingNewline(_ s: String) -> String {
        let u = Array(s.unicodeScalars)
        if u.count >= 4 && u[0] == "\r" && u[1] == "\n" && u[u.count - 2] == "\r" && u[u.count - 1] == "\n" {
            return String(String.UnicodeScalarView(u[2..<(u.count - 2)]))
        }
        if u.count >= 2 && u[0] == "\n" && u[u.count - 1] == "\n" {
            return String(String.UnicodeScalarView(u[1..<(u.count - 1)]))
        }
        return s
    }

    /// 解析 ISO-8601 时间戳为 (Unix秒, 纳秒)，兼容带/不带小数秒及 Z / ±HH:MM 时区，避免字符串排序误把 "04Z" 排在 "04.100Z" 之后
    static func parseISO8601Timestamp(_ raw: String) -> (sec: Int64, nanos: Int64)? {
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard s.count >= 19 else { return nil }
        let chars = Array(s.utf8)
        func digits(_ start: Int, _ count: Int) -> Int? {
            guard start + count <= chars.count else { return nil }
            var val = 0
            for i in start..<(start + count) {
                let c = chars[i]
                guard c >= 48 && c <= 57 else { return nil }
                val = val * 10 + Int(c - 48)
            }
            return val
        }
        guard chars[4] == 45, chars[7] == 45, (chars[10] == 84 || chars[10] == 116 || chars[10] == 32),
              chars[13] == 58, chars[16] == 58,
              let year = digits(0, 4), let month = digits(5, 2), let day = digits(8, 2),
              let hour = digits(11, 2), let minute = digits(14, 2), let second = digits(17, 2),
              (1...12).contains(month), (1...31).contains(day),
              (0...23).contains(hour), (0...59).contains(minute), (0...60).contains(second) else {
            return nil
        }
        var idx = 19
        var nanos: Int64 = 0
        if idx < chars.count && chars[idx] == 46 {
            idx += 1
            let fracStart = idx
            var scale: Int64 = 100_000_000
            while idx < chars.count && chars[idx] >= 48 && chars[idx] <= 57 {
                if scale > 0 {
                    nanos += Int64(chars[idx] - 48) * scale
                    scale /= 10
                }
                idx += 1
            }
            if idx == fracStart { return nil }
        }
        var tzOffsetSec: Int64 = 0
        if idx < chars.count {
            let tc = chars[idx]
            if tc == 90 || tc == 122 {
                idx += 1
            } else if tc == 43 || tc == 45 {
                let sign: Int64 = (tc == 43) ? 1 : -1
                idx += 1
                guard let tzH = digits(idx, 2) else { return nil }
                idx += 2
                if idx < chars.count && chars[idx] == 58 { idx += 1 }
                let tzM: Int
                if idx + 2 <= chars.count, let m = digits(idx, 2) {
                    tzM = m
                    idx += 2
                } else {
                    tzM = 0
                }
                tzOffsetSec = sign * Int64(tzH * 3600 + tzM * 60)
            } else {
                return nil
            }
        }
        guard idx == chars.count else { return nil }
        var tmVal = tm()
        tmVal.tm_year = Int32(year - 1900)
        tmVal.tm_mon = Int32(month - 1)
        tmVal.tm_mday = Int32(day)
        tmVal.tm_hour = Int32(hour)
        tmVal.tm_min = Int32(minute)
        tmVal.tm_sec = Int32(second)
        let utcSec = Int64(timegm(&tmVal))
        return (utcSec - tzOffsetSec, nanos)
    }

    private static func storageRootForAgent(_ agent: String) -> String {
        let env = ProcessInfo.processInfo.environment
        let raw: String
        switch agent {
        case "agy":
            raw = env["AGY_BRAIN_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain")
        case "codex":
            raw = env["CODEX_HOME"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex")
        case "claude":
            raw = env["CLAUDE_PROJECTS_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".claude/projects")
        case "zcode":
            raw = env["ZCODE_DB_PATH"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".zcode/cli/db/db.sqlite")
        case "opencode":
            if let custom = env["OPENCODE_DB_PATH"], !custom.isEmpty {
                raw = custom
            } else if let xdg = env["XDG_DATA_HOME"], !xdg.isEmpty {
                raw = (xdg as NSString).appendingPathComponent("opencode/opencode.db")
            } else {
                raw = (NSHomeDirectory() as NSString).appendingPathComponent(".local/share/opencode/opencode.db")
            }
        default:
            raw = SynapseConfigStore.homeDirURL.path
        }
        let cacheKey = "\(agent)|\(raw)"
        cacheLock.lock()
        if let hit = canonicalRootCache[cacheKey] {
            cacheLock.unlock()
            return hit
        }
        cacheLock.unlock()
        let resolved = canonicalPath(raw)
        cacheLock.lock()
        if canonicalRootCache.count > 64 { canonicalRootCache.removeAll() }
        canonicalRootCache[cacheKey] = resolved
        cacheLock.unlock()
        return resolved
    }

    /// 按需返回外部数据源文件签名（用于感知 DB / WAL / 索引变化，避免数据未变时反复打开大型 SQLite，同时变化后立即刷新）
    private static func sourceSignatureForAgent(_ agent: String) -> String {
        let env = ProcessInfo.processInfo.environment
        switch agent {
        case "agy":
            let brain = env["AGY_BRAIN_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain")
            let dbPath = ((brain as NSString).deletingLastPathComponent as NSString).appendingPathComponent("conversation_summaries.db")
            return sqliteDbSignature(dbPath)
        case "codex":
            let home = env["CODEX_HOME"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex")
            let idx = (home as NSString).appendingPathComponent("session_index.jsonl")
            let db = (home as NSString).appendingPathComponent("state_5.sqlite")
            return "\(fileStatSignature(idx))|\(sqliteDbSignature(db))"
        case "zcode":
            let db = env["ZCODE_DB_PATH"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".zcode/cli/db/db.sqlite")
            return sqliteDbSignature(db)
        case "opencode":
            let db: String
            if let custom = env["OPENCODE_DB_PATH"], !custom.isEmpty {
                db = custom
            } else if let xdg = env["XDG_DATA_HOME"], !xdg.isEmpty {
                db = (xdg as NSString).appendingPathComponent("opencode/opencode.db")
            } else {
                db = (NSHomeDirectory() as NSString).appendingPathComponent(".local/share/opencode/opencode.db")
            }
            return sqliteDbSignature(db)
        case "claude":
            let dir = env["CLAUDE_PROJECTS_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".claude/projects")
            return fileStatSignature(dir)
        default:
            return ""
        }
    }

    /// 单连接批量只读 SQLite 查询（IN 子句），沿用 mode=ro -> query_only=ON -> immutable=1 三段安全降级
    private static func querySQLiteReadOnlyBatch<T>(
        dbPath: String,
        sqlBuilder: (_ placeholders: String) -> String,
        ids: [String],
        busyMs: Int32 = 200,
        parseRow: (OpaquePointer) -> (key: String, value: T)?
    ) -> [String: T]? {
        guard !ids.isEmpty, FileManager.default.fileExists(atPath: dbPath) else { return [:] }
        let attempts: [(uri: String, flags: Int32, queryOnly: Bool)] = [
            ("file:\(dbPath)?mode=ro", SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, false),
            ("file:\(dbPath)", SQLITE_OPEN_READWRITE | SQLITE_OPEN_URI, true),
            ("file:\(dbPath)?mode=ro&immutable=1", SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, false),
        ]
        for attempt in attempts {
            var db: OpaquePointer?
            let openRc = sqlite3_open_v2(attempt.uri, &db, attempt.flags, nil)
            guard openRc == SQLITE_OK, let handle = db else {
                if db != nil { sqlite3_close(db) }
                if isSQLiteTransientCode(openRc) { return nil }
                if openRc == SQLITE_CANTOPEN || openRc == SQLITE_READONLY || openRc == SQLITE_PERM {
                    continue
                }
                return nil
            }
            defer { sqlite3_close(handle) }
            sqlite3_busy_timeout(handle, busyMs)
            if attempt.queryOnly {
                sqlite3_exec(handle, "PRAGMA query_only = ON;", nil, nil, nil)
            }
            var result: [String: T] = [:]
            var retryNextAttempt = false
            let chunkSize = 200
            var offset = 0
            let T_DEST = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
            while offset < ids.count {
                let end = min(offset + chunkSize, ids.count)
                let slice = Array(ids[offset..<end])
                let placeholders = Array(repeating: "?", count: slice.count).joined(separator: ",")
                let sql = sqlBuilder(placeholders)
                var stmt: OpaquePointer?
                let prepRc = sqlite3_prepare_v2(handle, sql, -1, &stmt, nil)
                if prepRc != SQLITE_OK {
                    if isSQLiteTransientCode(prepRc) { return nil }
                    if prepRc == SQLITE_CANTOPEN || prepRc == SQLITE_READONLY || prepRc == SQLITE_PERM {
                        retryNextAttempt = true
                        break
                    }
                    return nil
                }
                defer { sqlite3_finalize(stmt) }
                if let s = stmt {
                    for (idx, val) in slice.enumerated() {
                        sqlite3_bind_text(s, Int32(idx + 1), val, -1, T_DEST)
                    }
                    var stepRc = sqlite3_step(s)
                    while stepRc == SQLITE_ROW {
                        if let kv = parseRow(s) {
                            result[kv.key] = kv.value
                        }
                        stepRc = sqlite3_step(s)
                    }
                    if stepRc != SQLITE_DONE {
                        if isSQLiteTransientCode(stepRc) { return nil }
                        if stepRc == SQLITE_CANTOPEN || stepRc == SQLITE_READONLY || stepRc == SQLITE_PERM {
                            retryNextAttempt = true
                            break
                        }
                        return nil
                    }
                }
                offset = end
            }
            if retryNextAttempt { continue }
            return result
        }
        return nil
    }

    private static func isSQLiteTransientCode(_ rc: Int32) -> Bool {
        return rc == SQLITE_BUSY || rc == SQLITE_LOCKED || rc == SQLITE_PROTOCOL
    }

    /// 针对 WAL 模式 SQLite 的只读查询封装：
    /// 1) 首选 mode=ro；
    /// 2) 当 WAL 的 -shm 被宿主（如 Antigravity language_server）重建/短暂不可用而触发 SQLITE_CANTOPEN(14) 时，
    ///    切到 SQLITE_OPEN_READWRITE + PRAGMA query_only=ON（不写数据、可挂接 WAL 读最新重命名、仍正常感知 BEGIN EXCLUSIVE 返回 SQLITE_BUSY）；
    /// 3) 仅当目录只读导致上述仍报 SQLITE_CANTOPEN/SQLITE_READONLY 时，才退回 mode=ro&immutable=1（绝不吞掉 SQLITE_BUSY）。
    private static func querySQLiteReadOnly(
        dbPath: String,
        sql: String,
        bindId: String,
        busyMs: Int32 = 200,
        notFoundArchived: Bool = false,
        parseRow: (OpaquePointer) -> SessionTitleLookup
    ) -> SessionTitleLookup {
        let attempts: [(uri: String, flags: Int32, queryOnly: Bool)] = [
            ("file:\(dbPath)?mode=ro", SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, false),
            ("file:\(dbPath)", SQLITE_OPEN_READWRITE | SQLITE_OPEN_URI, true),
            ("file:\(dbPath)?mode=ro&immutable=1", SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, false),
        ]
        var lastRc: Int32 = SQLITE_ERROR
        for attempt in attempts {
            var db: OpaquePointer?
            let openRc = sqlite3_open_v2(attempt.uri, &db, attempt.flags, nil)
            guard openRc == SQLITE_OK, let handle = db else {
                if db != nil { sqlite3_close(db) }
                lastRc = openRc
                if isSQLiteTransientCode(openRc) { return .transientError }
                if openRc == SQLITE_CANTOPEN || openRc == SQLITE_READONLY || openRc == SQLITE_PERM {
                    continue
                }
                return .transientError
            }
            defer { sqlite3_close(handle) }
            sqlite3_busy_timeout(handle, busyMs)
            if attempt.queryOnly {
                sqlite3_exec(handle, "PRAGMA query_only = ON;", nil, nil, nil)
            }
            var stmt: OpaquePointer?
            let prepRc = sqlite3_prepare_v2(handle, sql, -1, &stmt, nil)
            if prepRc != SQLITE_OK {
                lastRc = prepRc
                if isSQLiteTransientCode(prepRc) { return .transientError }
                if prepRc == SQLITE_CANTOPEN || prepRc == SQLITE_READONLY || prepRc == SQLITE_PERM {
                    continue
                }
                return .transientError
            }
            defer { sqlite3_finalize(stmt) }
            let T = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
            sqlite3_bind_text(stmt, 1, bindId, -1, T)
            let stepRc = sqlite3_step(stmt)
            if stepRc == SQLITE_ROW, let s = stmt {
                return parseRow(s)
            } else if stepRc == SQLITE_DONE {
                return .unnamed(archived: notFoundArchived, rowFound: false)
            }
            lastRc = stepRc
            if isSQLiteTransientCode(stepRc) { return .transientError }
            if stepRc == SQLITE_CANTOPEN || stepRc == SQLITE_READONLY || stepRc == SQLITE_PERM {
                continue
            }
            return .transientError
        }
        _ = lastRc
        return .transientError
    }

    private enum SQLiteScalarQueryResult<T> {
        case found(T)
        case notFound
        case transientError
    }

    private static func querySQLiteReadOnlyValue<T>(
        dbPath: String,
        sql: String,
        bind: (OpaquePointer) -> Void,
        busyMs: Int32 = 200,
        parseRow: (OpaquePointer) -> T?
    ) -> SQLiteScalarQueryResult<T> {
        let attempts: [(uri: String, flags: Int32, queryOnly: Bool)] = [
            ("file:\(dbPath)?mode=ro", SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, false),
            ("file:\(dbPath)", SQLITE_OPEN_READWRITE | SQLITE_OPEN_URI, true),
            ("file:\(dbPath)?mode=ro&immutable=1", SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, false),
        ]
        for attempt in attempts {
            var db: OpaquePointer?
            let openRc = sqlite3_open_v2(attempt.uri, &db, attempt.flags, nil)
            guard openRc == SQLITE_OK, let handle = db else {
                if db != nil { sqlite3_close(db) }
                if isSQLiteTransientCode(openRc) { return .transientError }
                if openRc == SQLITE_CANTOPEN || openRc == SQLITE_READONLY || openRc == SQLITE_PERM {
                    continue
                }
                return .transientError
            }
            defer { sqlite3_close(handle) }
            sqlite3_busy_timeout(handle, busyMs)
            if attempt.queryOnly {
                sqlite3_exec(handle, "PRAGMA query_only = ON;", nil, nil, nil)
            }
            var stmt: OpaquePointer?
            let prepRc = sqlite3_prepare_v2(handle, sql, -1, &stmt, nil)
            if prepRc != SQLITE_OK {
                if isSQLiteTransientCode(prepRc) { return .transientError }
                if prepRc == SQLITE_CANTOPEN || prepRc == SQLITE_READONLY || prepRc == SQLITE_PERM {
                    continue
                }
                return .transientError
            }
            defer { sqlite3_finalize(stmt) }
            if let s = stmt {
                bind(s)
                let stepRc = sqlite3_step(s)
                if stepRc == SQLITE_ROW {
                    if let val = parseRow(s) {
                        return .found(val)
                    }
                    return .notFound
                } else if stepRc == SQLITE_DONE {
                    return .notFound
                }
                if isSQLiteTransientCode(stepRc) { return .transientError }
                if stepRc == SQLITE_CANTOPEN || stepRc == SQLITE_READONLY || stepRc == SQLITE_PERM {
                    continue
                }
            }
            return .transientError
        }
        return .transientError
    }

    private static func loadCodexSessionIndexTitles(codexHome: String) -> CodexIndexLoadResult {
        let idxPath = (codexHome as NSString).appendingPathComponent("session_index.jsonl")
        let fm = FileManager.default
        guard fm.fileExists(atPath: idxPath) else {
            return .missing
        }
        guard let attrs = try? fm.attributesOfItem(atPath: idxPath) else {
            return .transientEmpty
        }
        let mtime = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        let size = (attrs[.size] as? NSNumber)?.uint64Value ?? 0
        if size == 0 {
            return .transientEmpty
        }

        cacheLock.lock()
        if let cached = codexIndexCache,
           cached.path == idxPath,
           cached.mtime == mtime,
           cached.size == size {
            let result = cached.titles
            cacheLock.unlock()
            return .loaded(result)
        }
        cacheLock.unlock()

        guard let text = try? String(contentsOfFile: idxPath, encoding: .utf8) else {
            return .transientEmpty
        }
        if text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return .transientEmpty
        }
        var best: [String: (title: String, updatedAt: String, parsed: (sec: Int64, nanos: Int64)?)] = [:]
        for rawLine in splitJSONLLines(text) {
            let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty,
                  let data = trimmed.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let sid = (obj["id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !sid.isEmpty,
                  let rawName = obj["thread_name"] as? String,
                  let clean = sanitizeSingleLineTitle(rawName, maxLen: 44),
                  !clean.isEmpty else {
                continue
            }
            let updatedAt = (obj["updated_at"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let parsed = parseISO8601Timestamp(updatedAt)
            if let prev = best[sid] {
                let take: Bool
                if let p = parsed, let pp = prev.parsed {
                    take = (p.sec > pp.sec) || (p.sec == pp.sec && p.nanos >= pp.nanos)
                } else if parsed != nil && prev.parsed == nil {
                    take = true
                } else if parsed == nil && prev.parsed != nil {
                    take = false
                } else {
                    take = prev.updatedAt.isEmpty || updatedAt.isEmpty || updatedAt >= prev.updatedAt
                }
                if take {
                    best[sid] = (clean, updatedAt, parsed)
                }
            } else {
                best[sid] = (clean, updatedAt, parsed)
            }
        }
        if best.isEmpty {
            return .transientEmpty
        }
        let titles = best.mapValues(\.title)
        cacheLock.lock()
        codexIndexCache = (idxPath, mtime, size, titles)
        cacheLock.unlock()
        return .loaded(titles)
    }

    /// Codex 会话名严格以 session_index.jsonl 最新有效 thread_name 为准；state_5.sqlite 仅读取 archived，绝不把 threads.title 原始首条提问当标题
    private static func lookupCodexSession(sessionId: String, lastKnownGood: (title: String, archived: Bool)?) -> SessionTitleLookup {
        guard !sessionId.isEmpty else { return .unnamed(archived: false) }
        let codexHome = ProcessInfo.processInfo.environment["CODEX_HOME"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex")
        let indexLoad = loadCodexSessionIndexTitles(codexHome: codexHome)
        let indexTitle: String?
        let indexTransientEmpty: Bool
        switch indexLoad {
        case .loaded(let titles):
            indexTitle = titles[sessionId]
            indexTransientEmpty = false
        case .transientEmpty:
            indexTitle = nil
            indexTransientEmpty = true
        case .missing:
            indexTitle = nil
            indexTransientEmpty = false
        }

        var archived = false
        var dbBusy = false
        let dbPath = (codexHome as NSString).appendingPathComponent("state_5.sqlite")
        if FileManager.default.fileExists(atPath: dbPath) {
            let dbRes = querySQLiteReadOnly(
                dbPath: dbPath,
                sql: "SELECT archived FROM threads WHERE id = ? LIMIT 1",
                bindId: sessionId
            ) { stmt in
                .unnamed(archived: sqlite3_column_int(stmt, 0) != 0, rowFound: true)
            }
            switch dbRes {
            case .unnamed(let arch, _): archived = arch
            case .found(_, let arch, _): archived = arch
            case .transientError: dbBusy = true
            }
        }

        if let title = indexTitle, !title.isEmpty {
            if dbBusy {
                return .found(title: title, archived: lastKnownGood?.archived ?? false, partial: true)
            }
            return .found(title: title, archived: archived, partial: false)
        }
        if indexTransientEmpty {
            if let lkg = lastKnownGood {
                let effectiveArchived = dbBusy ? lkg.archived : archived
                return .found(title: lkg.title, archived: effectiveArchived, partial: true)
            }
            return .transientError
        }
        if dbBusy {
            return .transientError
        }
        return .unnamed(archived: archived)
    }

    /// 严格读取 Antigravity 维护的 conversation_summaries.db 真实会话名（WAL 模式 SQLITE_CANTOPEN 自动切 query_only=ON，繁忙/短暂空值返回 transientError 保留上一次可信名，绝不退回 transcript.jsonl 泄露原始指令）
    private static func lookupAGYSessionTitle(sessionId: String, hasLastKnownGood: Bool) -> SessionTitleLookup {
        guard !sessionId.isEmpty else { return .unnamed(archived: false) }
        let brain = ProcessInfo.processInfo.environment["AGY_BRAIN_DIR"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain")
        let dbPath = ((brain as NSString).deletingLastPathComponent as NSString).appendingPathComponent("conversation_summaries.db")
        guard FileManager.default.fileExists(atPath: dbPath) else {
            return .unnamed(archived: false)
        }
        return querySQLiteReadOnly(
            dbPath: dbPath,
            sql: "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
            bindId: sessionId
        ) { stmt in
            if let c = sqlite3_column_text(stmt, 0),
               let t = sanitizeSingleLineTitle(String(cString: c), maxLen: 44), !t.isEmpty {
                return .found(title: t, archived: false)
            }
            return hasLastKnownGood ? .transientError : .unnamed(archived: false, rowFound: true)
        }
    }

    private static func lookupOpenCodeSession(sessionId: String, hasLastKnownGood: Bool = false) -> SessionTitleLookup {
        guard !sessionId.isEmpty else { return .unnamed(archived: false) }
        let env = ProcessInfo.processInfo.environment
        let dbPath: String
        if let custom = env["OPENCODE_DB_PATH"], !custom.isEmpty {
            dbPath = custom
        } else if let xdg = env["XDG_DATA_HOME"], !xdg.isEmpty {
            dbPath = (xdg as NSString).appendingPathComponent("opencode/opencode.db")
        } else {
            dbPath = (NSHomeDirectory() as NSString).appendingPathComponent(".local/share/opencode/opencode.db")
        }
        guard FileManager.default.fileExists(atPath: dbPath) else { return .unnamed(archived: false) }
        var sawCleanMiss = false
        var matchedRowArchived: Bool? = nil
        for sql in [
            "SELECT title, time_archived FROM session_v2 WHERE id = ? LIMIT 1",
            "SELECT title, time_archived FROM session WHERE id = ? LIMIT 1",
        ] {
            let res = querySQLiteReadOnly(dbPath: dbPath, sql: sql, bindId: sessionId) { stmt in
                let archived = sqlite3_column_type(stmt, 1) != SQLITE_NULL
                if let c = sqlite3_column_text(stmt, 0),
                   let t = sanitizeSingleLineTitle(String(cString: c), maxLen: 44), !t.isEmpty {
                    return .found(title: t, archived: archived)
                }
                return .unnamed(archived: archived, rowFound: true)
            }
            switch res {
            case .found:
                return res
            case .unnamed(let archived, let rowFound):
                sawCleanMiss = true
                if rowFound && matchedRowArchived == nil {
                    matchedRowArchived = archived
                }
                continue
            case .transientError:
                continue
            }
        }
        if let arch = matchedRowArchived {
            return hasLastKnownGood ? .transientError : .unnamed(archived: arch, rowFound: true)
        }
        return sawCleanMiss ? .unnamed(archived: false, rowFound: false) : .transientError
    }

    private static func lookupClaudeSession(sessionId: String) -> SessionTitleLookup {
        guard !sessionId.isEmpty else { return .unnamed(archived: false) }
        let root = ProcessInfo.processInfo.environment["CLAUDE_PROJECTS_DIR"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".claude/projects")
        let fm = FileManager.default
        guard let projects = try? fm.contentsOfDirectory(atPath: root) else {
            return .unnamed(archived: false)
        }
        for proj in projects {
            let idxPath = ((root as NSString).appendingPathComponent(proj) as NSString)
                .appendingPathComponent("sessions-index.json")
            guard fm.fileExists(atPath: idxPath),
                  let data = try? Data(contentsOf: URL(fileURLWithPath: idxPath)),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let entries = obj["entries"] as? [[String: Any]] else {
                continue
            }
            for entry in entries {
                guard (entry["sessionId"] as? String) == sessionId else { continue }
                let rawTitle = (entry["customTitle"] as? String) ?? (entry["summary"] as? String)
                if let r = rawTitle, let clean = sanitizeSingleLineTitle(r, maxLen: 44), !clean.isEmpty {
                    return .found(title: clean, archived: false)
                }
                return .unnamed(archived: false, rowFound: true)
            }
        }
        return .unnamed(archived: false)
    }

    private static let cacheLock = NSLock()
    private static var sessionMetaCache: [String: (title: String?, archived: Bool, fetchedAt: TimeInterval, sourceSig: String)] = [:]
    private static var anchorSummaryCache: [String: (display: String?, full: String?)] = [:]
    /// 按不可变锚点指纹缓存已验签的原始消息正文（与 sessionTitle 解耦，避免标题解析完成或改名后重复扫描十几 MB 的 JSONL）
    private static var anchorBodyCache: [String: String?] = [:]

    private static func anchorBodyCacheKey(
        obj: [String: Any],
        targetAgent: String,
        targetSession: String
    ) -> String? {
        guard let taskId = obj["task"] as? String,
              let binding = obj["binding"] as? [String: Any],
              let markerRaw = obj["marker"] as? String,
              let expectedSha = obj["sha256"] as? String,
              !expectedSha.isEmpty else {
            return nil
        }
        let marker = markerRaw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !marker.isEmpty, !targetSession.isEmpty else { return nil }
        let anchorKeyStr = "\(binding["anchor"] ?? "")"
        guard !anchorKeyStr.isEmpty else { return nil }
        let bindingPathRaw = (binding["transcript"] as? String)
            ?? (binding["rollout"] as? String)
            ?? (binding["jsonl"] as? String)
            ?? ""
        let bindingMsgRaw = (binding["message"] as? String) ?? ""
        let storageRoot = storageRootForAgent(targetAgent)
        return "\(taskId)|\(targetAgent)|\(targetSession)|\(anchorKeyStr)|\(bindingMsgRaw)|\(bindingPathRaw)|\(marker)|\(expectedSha)|\(storageRoot)"
    }

    private static func cachedAnchorSummaryOnly(
        obj: [String: Any],
        targetAgent: String,
        targetSession: String,
        sessionTitle: String?
    ) -> (display: String?, full: String?) {
        guard let key = anchorBodyCacheKey(obj: obj, targetAgent: targetAgent, targetSession: targetSession) else {
            return (nil, nil)
        }
        cacheLock.lock()
        let hitOpt = anchorBodyCache[key]
        cacheLock.unlock()
        guard let bodyOpt = hitOpt, let body = bodyOpt else {
            return (nil, nil)
        }
        let ex = TaskSummaryExtractor.extract(rawText: body, sessionTitle: sessionTitle)
        return (ex?.display, ex?.full)
    }

    /// 批量流式预热旧记录锚点正文：同一 JSONL / rollout 文件仅流式扫描一次（C getline + 字节预过滤），杜绝多任务重复全量加载十几 MB 文件
    private static func prefetchAnchorBodies(_ rawObjs: [(taskDir: String, obj: [String: Any])]) {
        struct PendingAGY {
            let cacheKey: String
            let anchorStep: Int
            let marker: String
            let expectedSha: String
        }
        struct PendingCodex {
            let cacheKey: String
            let targetSession: String
            let anchorLine: Int
            let marker: String
            let expectedSha: String
            let resolvedPath: String
        }
        struct PendingClaude {
            let cacheKey: String
            let targetSession: String
            let anchorLine: Int
            let marker: String
            let expectedSha: String
            let resolvedPath: String
        }

        var agyByPath: [String: [PendingAGY]] = [:]
        var codexByPath: [String: [PendingCodex]] = [:]
        var codexSessions: Set<String> = []
        var claudeByPath: [String: [PendingClaude]] = [:]

        let env = ProcessInfo.processInfo.environment
        let agyBrainResolved = canonicalPath(env["AGY_BRAIN_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain"))
        let codexHomeResolved = canonicalPath(env["CODEX_HOME"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex"))
        let claudeRootResolved = canonicalPath(env["CLAUDE_PROJECTS_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".claude/projects"))

        for (_, obj) in rawObjs {
            let explicitTitle = (obj["title"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let storedSummary = (obj["summary"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let storedFull = (obj["summaryFull"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let promptRaw = (obj["prompt"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            if (explicitTitle?.isEmpty == false) || (storedFull?.isEmpty == false) || (storedSummary?.isEmpty == false) || (promptRaw?.isEmpty == false) {
                continue
            }
            guard let target = obj["targetAgent"] as? String,
                  let session = obj["targetSession"] as? String,
                  !session.isEmpty,
                  let binding = obj["binding"] as? [String: Any],
                  let markerRaw = obj["marker"] as? String,
                  let expectedSha = obj["sha256"] as? String,
                  !expectedSha.isEmpty,
                  let cacheKey = anchorBodyCacheKey(obj: obj, targetAgent: target, targetSession: session) else {
                continue
            }
            let marker = markerRaw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !marker.isEmpty else { continue }

            cacheLock.lock()
            let alreadyCached = anchorBodyCache.keys.contains(cacheKey)
            cacheLock.unlock()
            if alreadyCached { continue }

            if target == "agy", let anchorStep = binding["anchor"] as? Int {
                let path = (binding["transcript"] as? String)
                    ?? (((agyBrainResolved as NSString).appendingPathComponent(session) as NSString)
                        .appendingPathComponent(".system_generated/logs/transcript_full.jsonl"))
                let resolvedPath = canonicalPath(path)
                let expectedPrefix = (agyBrainResolved as NSString).appendingPathComponent(session) + "/"
                if resolvedPath.hasPrefix(expectedPrefix) {
                    agyByPath[resolvedPath, default: []].append(PendingAGY(cacheKey: cacheKey, anchorStep: anchorStep, marker: marker, expectedSha: expectedSha))
                } else {
                    cacheLock.lock(); anchorBodyCache[cacheKey] = nil; cacheLock.unlock()
                }
            } else if target == "codex", let anchorLine = binding["anchor"] as? Int, anchorLine >= 1,
                      let rollout = binding["rollout"] as? String {
                let resolvedPath = canonicalPath(rollout)
                if resolvedPath.hasPrefix(codexHomeResolved + "/") {
                    codexByPath[resolvedPath, default: []].append(PendingCodex(cacheKey: cacheKey, targetSession: session, anchorLine: anchorLine, marker: marker, expectedSha: expectedSha, resolvedPath: resolvedPath))
                    codexSessions.insert(session)
                } else {
                    cacheLock.lock(); anchorBodyCache[cacheKey] = nil; cacheLock.unlock()
                }
            } else if target == "claude", let anchorLine = binding["anchor"] as? Int, anchorLine >= 1,
                      let path = (binding["jsonl"] as? String) ?? (binding["transcript"] as? String) {
                let resolvedPath = canonicalPath(path)
                let expectedSuffix = "/\(session).jsonl"
                if resolvedPath.hasPrefix(claudeRootResolved + "/") && resolvedPath.hasSuffix(expectedSuffix) {
                    claudeByPath[resolvedPath, default: []].append(PendingClaude(cacheKey: cacheKey, targetSession: session, anchorLine: anchorLine, marker: marker, expectedSha: expectedSha, resolvedPath: resolvedPath))
                } else {
                    cacheLock.lock(); anchorBodyCache[cacheKey] = nil; cacheLock.unlock()
                }
            }
        }

        // 1) AGY：每个 transcript_full.jsonl 仅流式扫一次，且仅对含 "step_index" + "USER_INPUT" 的行做 JSON 解析
        for (path, reqs) in agyByPath {
            var remainingByStep: [Int: [PendingAGY]] = [:]
            for r in reqs {
                remainingByStep[r.anchorStep, default: []].append(r)
            }
            var foundBodies: [String: String] = [:]
            _ = streamFileLines(path) { _, ptr, len in
                if len == 0 { return true }
                guard strstr(ptr, "\"USER_INPUT\"") != nil, strstr(ptr, "\"step_index\"") != nil else {
                    return true
                }
                let data = Data(bytes: ptr, count: len)
                guard let row = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let step = row["step_index"] as? Int,
                      let matchedReqs = remainingByStep[step] else {
                    return true
                }
                if (row["type"] as? String) == "USER_INPUT",
                   (row["source"] as? String) == "USER_EXPLICIT",
                   (row["status"] as? String) == "DONE",
                   let body = row["content"] as? String {
                    let trimmed = body.trimmingCharacters(in: .whitespacesAndNewlines)
                    if trimmed.hasPrefix("<USER_REQUEST>"),
                       trimmed.components(separatedBy: "<USER_REQUEST>").count == 2,
                       trimmed.components(separatedBy: "</USER_REQUEST>").count == 2,
                       let endRange = trimmed.range(of: "</USER_REQUEST>") {
                        let startIdx = trimmed.index(trimmed.startIndex, offsetBy: "<USER_REQUEST>".count)
                        let inner = stripOneWrappingNewline(String(trimmed[startIdx..<endRange.lowerBound]))
                        let innerSha = TaskSummaryExtractor.sha256Hex(inner)
                        for req in matchedReqs {
                            if inner.hasPrefix(req.marker) && innerSha == req.expectedSha {
                                foundBodies[req.cacheKey] = inner
                            }
                        }
                    }
                }
                remainingByStep.removeValue(forKey: step)
                return !remainingByStep.isEmpty
            }
            cacheLock.lock()
            for r in reqs {
                anchorBodyCache[r.cacheKey] = foundBodies[r.cacheKey]
            }
            cacheLock.unlock()
        }

        // 2) Codex：一次批量查询 state_5.sqlite 校验 rollout_path，再对每个 rollout 文件流式扫一次
        if !codexByPath.isEmpty {
            let dbPath = (codexHomeResolved as NSString).appendingPathComponent("state_5.sqlite")
            let hasDb = FileManager.default.fileExists(atPath: dbPath)
            var dbRolloutMap: [String: String]? = nil
            if hasDb {
                dbRolloutMap = querySQLiteReadOnlyBatch(
                    dbPath: dbPath,
                    sqlBuilder: { ph in "SELECT id, rollout_path FROM threads WHERE id IN (\(ph))" },
                    ids: Array(codexSessions)
                ) { stmt in
                    guard let idC = sqlite3_column_text(stmt, 0),
                          let rpC = sqlite3_column_text(stmt, 1) else { return nil }
                    return (String(cString: idC), canonicalPath(String(cString: rpC)))
                }
            }
            for (path, reqs) in codexByPath {
                if hasDb && dbRolloutMap == nil {
                    // DB 瞬时繁忙：不写入负缓存，下次重试
                    continue
                }
                var verifiedReqs: [PendingCodex] = []
                for r in reqs {
                    if let map = dbRolloutMap {
                        if map[r.targetSession] == r.resolvedPath {
                            verifiedReqs.append(r)
                        } else {
                            cacheLock.lock(); anchorBodyCache[r.cacheKey] = nil; cacheLock.unlock()
                        }
                    } else {
                        verifiedReqs.append(r)
                    }
                }
                guard !verifiedReqs.isEmpty else { continue }
                let neededLines = Set(verifiedReqs.map(\.anchorLine))
                var metaIds: Set<String> = []
                var capturedLines: [Int: Data] = [:]
                _ = streamFileLines(path) { lineNum, ptr, len in
                    if len > 0 && strstr(ptr, "session_meta") != nil {
                        let d = Data(bytes: ptr, count: len)
                        if let metaObj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                           (metaObj["type"] as? String) == "session_meta",
                           let payload = metaObj["payload"] as? [String: Any],
                           let metaId = (payload["id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                           !metaId.isEmpty {
                            metaIds.insert(metaId)
                        }
                    }
                    if neededLines.contains(lineNum) && len > 0 {
                        capturedLines[lineNum] = Data(bytes: ptr, count: len)
                    }
                    return true
                }
                var foundBodies: [String: String] = [:]
                for r in verifiedReqs {
                    let metaConflict = metaIds.contains { $0 != r.targetSession }
                    let sawMatchingMeta = metaIds.contains(r.targetSession)
                    let fallbackOwnerOk = hasDb || sawMatchingMeta || (path as NSString).lastPathComponent.contains(r.targetSession)
                    if !metaConflict && fallbackOwnerOk,
                       let data = capturedLines[r.anchorLine],
                       let row = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       (row["type"] as? String) == "response_item",
                       let payload = row["payload"] as? [String: Any],
                       (payload["type"] as? String) == "message",
                       (payload["role"] as? String) == "user",
                       let parts = payload["content"] as? [[String: Any]] {
                        let txt = parts
                            .filter { ($0["type"] as? String) == "input_text" }
                            .compactMap { $0["text"] as? String }
                            .joined(separator: "\n")
                        if !txt.isEmpty && txt.hasPrefix(r.marker) && TaskSummaryExtractor.sha256Hex(txt) == r.expectedSha {
                            foundBodies[r.cacheKey] = txt
                        }
                    }
                }
                cacheLock.lock()
                for r in verifiedReqs {
                    anchorBodyCache[r.cacheKey] = foundBodies[r.cacheKey]
                }
                cacheLock.unlock()
            }
        }

        // 3) Claude：每个会话 jsonl 仅流式扫一次
        for (path, reqs) in claudeByPath {
            let siblingIdx = ((path as NSString).deletingLastPathComponent as NSString).appendingPathComponent("sessions-index.json")
            var indexFullPathBySession: [String: String] = [:]
            if FileManager.default.fileExists(atPath: siblingIdx),
               let idxData = try? Data(contentsOf: URL(fileURLWithPath: siblingIdx)),
               let idxObj = try? JSONSerialization.jsonObject(with: idxData) as? [String: Any],
               let entries = idxObj["entries"] as? [[String: Any]] {
                for entry in entries {
                    if let sid = entry["sessionId"] as? String,
                       let fp = (entry["fullPath"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                       !fp.isEmpty {
                        indexFullPathBySession[sid] = canonicalPath(fp)
                    }
                }
            }
            var verifiedReqs: [PendingClaude] = []
            for r in reqs {
                if let expectedFp = indexFullPathBySession[r.targetSession], expectedFp != path {
                    cacheLock.lock(); anchorBodyCache[r.cacheKey] = nil; cacheLock.unlock()
                } else {
                    verifiedReqs.append(r)
                }
            }
            guard !verifiedReqs.isEmpty else { continue }
            let maxLine = verifiedReqs.map(\.anchorLine).max() ?? 0
            let neededLines = Set(verifiedReqs.map(\.anchorLine))
            var capturedLines: [Int: Data] = [:]
            _ = streamFileLines(path) { lineNum, ptr, len in
                if neededLines.contains(lineNum) && len > 0 {
                    capturedLines[lineNum] = Data(bytes: ptr, count: len)
                }
                return lineNum < maxLine
            }
            var foundBodies: [String: String] = [:]
            for r in verifiedReqs {
                if let data = capturedLines[r.anchorLine],
                   let row = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                    let rowSid = ((row["sessionId"] as? String) ?? (row["session_id"] as? String))?
                        .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                    if rowSid.isEmpty || rowSid == r.targetSession {
                        let msg = (row["message"] as? [String: Any]) ?? row
                        let role = (msg["role"] as? String) ?? (row["type"] as? String)
                        if role == "user" {
                            var txt: String? = nil
                            if let s = msg["content"] as? String, !s.isEmpty {
                                txt = s
                            } else if let blocks = msg["content"] as? [[String: Any]] {
                                let hasTool = blocks.contains { ($0["type"] as? String) == "tool_use" }
                                if !hasTool {
                                    let joined = blocks
                                        .filter { ($0["type"] as? String) == "text" }
                                        .compactMap { $0["text"] as? String }
                                        .joined(separator: "\n")
                                    if !joined.isEmpty { txt = joined }
                                }
                            }
                            if let t = txt, t.hasPrefix(r.marker) && TaskSummaryExtractor.sha256Hex(t) == r.expectedSha {
                                foundBodies[r.cacheKey] = t
                            }
                        }
                    }
                }
            }
            cacheLock.lock()
            for r in verifiedReqs {
                anchorBodyCache[r.cacheKey] = foundBodies[r.cacheKey]
            }
            cacheLock.unlock()
        }
    }

    /// 只读且经 marker + SHA-256 + 真实索引/元数据归属校验的旧记录锚点摘要恢复（内存缓存原始正文，与 sessionTitle 解耦，不反复扫盘，不回写历史记录）
    private static func recoverAnchoredSummary(
        obj: [String: Any],
        targetAgent: String,
        targetSession: String,
        sessionTitle: String?
    ) -> (display: String?, full: String?) {
        guard let cacheKey = anchorBodyCacheKey(obj: obj, targetAgent: targetAgent, targetSession: targetSession),
              let binding = obj["binding"] as? [String: Any],
              let markerRaw = obj["marker"] as? String,
              let expectedSha = obj["sha256"] as? String else {
            return (nil, nil)
        }
        let marker = markerRaw.trimmingCharacters(in: .whitespacesAndNewlines)
        cacheLock.lock()
        if let bodyOpt = anchorBodyCache[cacheKey] {
            cacheLock.unlock()
            let ex = bodyOpt.flatMap { TaskSummaryExtractor.extract(rawText: $0, sessionTitle: sessionTitle) }
            return (ex?.display, ex?.full)
        }
        cacheLock.unlock()

        var recoveredBody: String? = nil
        var transientFailure = false

        if targetAgent == "agy", let anchorStep = binding["anchor"] as? Int {
            let brain = ProcessInfo.processInfo.environment["AGY_BRAIN_DIR"]
                ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain")
            let resolvedBrain = canonicalPath(brain)
            let path = (binding["transcript"] as? String)
                ?? (((resolvedBrain as NSString).appendingPathComponent(targetSession) as NSString)
                    .appendingPathComponent(".system_generated/logs/transcript_full.jsonl"))
            let resolvedPath = canonicalPath(path)
            let expectedPrefix = (resolvedBrain as NSString).appendingPathComponent(targetSession) + "/"
            if resolvedPath.hasPrefix(expectedPrefix) {
                _ = streamFileLines(resolvedPath) { _, ptr, len in
                    if len == 0 { return true }
                    guard strstr(ptr, "\"USER_INPUT\"") != nil, strstr(ptr, "\"step_index\"") != nil else {
                        return true
                    }
                    let data = Data(bytes: ptr, count: len)
                    guard let row = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                          (row["step_index"] as? Int) == anchorStep else {
                        return true
                    }
                    if (row["type"] as? String) == "USER_INPUT",
                       (row["source"] as? String) == "USER_EXPLICIT",
                       (row["status"] as? String) == "DONE",
                       let body = row["content"] as? String {
                        let trimmed = body.trimmingCharacters(in: .whitespacesAndNewlines)
                        if trimmed.hasPrefix("<USER_REQUEST>"),
                           trimmed.components(separatedBy: "<USER_REQUEST>").count == 2,
                           trimmed.components(separatedBy: "</USER_REQUEST>").count == 2,
                           let endRange = trimmed.range(of: "</USER_REQUEST>") {
                            let startIdx = trimmed.index(trimmed.startIndex, offsetBy: "<USER_REQUEST>".count)
                            let inner = stripOneWrappingNewline(String(trimmed[startIdx..<endRange.lowerBound]))
                            if inner.hasPrefix(marker) && TaskSummaryExtractor.sha256Hex(inner) == expectedSha {
                                recoveredBody = inner
                            }
                        }
                    }
                    return false
                }
            }
        } else if targetAgent == "zcode", let anchorSeq = binding["anchor"] as? Int {
            let hasMessageKey = binding.keys.contains("message")
            let expectedMsgId = (binding["message"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            if hasMessageKey && (expectedMsgId == nil || expectedMsgId?.isEmpty == true) {
                // binding 显式带 message 字段但为空或非法，直接拒绝
            } else {
                let dbPath = ProcessInfo.processInfo.environment["ZCODE_DB_PATH"]
                    ?? (NSHomeDirectory() as NSString).appendingPathComponent(".zcode/cli/db/db.sqlite")
                if FileManager.default.fileExists(atPath: dbPath) {
                    let sql = (expectedMsgId != nil)
                        ? "SELECT id, data FROM message WHERE id = ? AND session_id = ? AND sequence = ? LIMIT 1"
                        : "SELECT id, data FROM message WHERE session_id = ? AND sequence = ? LIMIT 1"
                    let qRes = querySQLiteReadOnlyValue(
                        dbPath: dbPath,
                        sql: sql,
                        bind: { stmt in
                            let T = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
                            if let mid = expectedMsgId {
                                sqlite3_bind_text(stmt, 1, mid, -1, T)
                                sqlite3_bind_text(stmt, 2, targetSession, -1, T)
                                sqlite3_bind_int(stmt, 3, Int32(anchorSeq))
                            } else {
                                sqlite3_bind_text(stmt, 1, targetSession, -1, T)
                                sqlite3_bind_int(stmt, 2, Int32(anchorSeq))
                            }
                        }
                    ) { stmt -> String? in
                        guard let idCStr = sqlite3_column_text(stmt, 0),
                              let dataCStr = sqlite3_column_text(stmt, 1) else { return nil }
                        let rowId = String(cString: idCStr)
                        if let mid = expectedMsgId, rowId != mid { return nil }
                        return String(cString: dataCStr)
                    }
                    switch qRes {
                    case .found(let rawData):
                        if let d = rawData.data(using: .utf8),
                           let mObj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                           let meta = mObj["metadata"] as? [String: Any],
                           let intent = meta["conversationInputIntent"] as? [String: Any],
                           let txt = intent["text"] as? String {
                            if txt.hasPrefix(marker) && TaskSummaryExtractor.sha256Hex(txt) == expectedSha {
                                recoveredBody = txt
                            }
                        }
                    case .transientError:
                        transientFailure = true
                    case .notFound:
                        break
                    }
                }
            }
        } else if targetAgent == "codex", let anchorLine = binding["anchor"] as? Int, anchorLine >= 1 {
            let codexHome = ProcessInfo.processInfo.environment["CODEX_HOME"]
                ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex")
            let resolvedHome = canonicalPath(codexHome)
            if let rollout = binding["rollout"] as? String {
                let resolvedPath = canonicalPath(rollout)
                let dbPath = (resolvedHome as NSString).appendingPathComponent("state_5.sqlite")
                var indexVerified = false
                if FileManager.default.fileExists(atPath: dbPath) {
                    let qRes = querySQLiteReadOnlyValue(
                        dbPath: dbPath,
                        sql: "SELECT rollout_path FROM threads WHERE id = ? LIMIT 1",
                        bind: { stmt in
                            let T = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
                            sqlite3_bind_text(stmt, 1, targetSession, -1, T)
                        }
                    ) { stmt -> String? in
                        guard let cstr = sqlite3_column_text(stmt, 0) else { return nil }
                        return canonicalPath(String(cString: cstr))
                    }
                    switch qRes {
                    case .found(let expectedRollout):
                        indexVerified = (expectedRollout == resolvedPath)
                    case .notFound:
                        indexVerified = false
                    case .transientError:
                        transientFailure = true
                        indexVerified = false
                    }
                } else {
                    // 无 state_5.sqlite 的极简夹具：允许但要求文件名含目标会话 ID 或 rollout 内 session_meta 匹配
                    indexVerified = true
                }

                if resolvedPath.hasPrefix(resolvedHome + "/") && indexVerified,
                   let content = try? String(contentsOfFile: resolvedPath, encoding: .utf8) {
                    let lines = splitJSONLLines(content)
                    var metaConflict = false
                    var sawMatchingMeta = false
                    for lineStr in lines where !lineStr.isEmpty {
                        if !lineStr.contains("session_meta") { continue }
                        if let d = lineStr.data(using: .utf8),
                           let metaObj = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                           (metaObj["type"] as? String) == "session_meta",
                           let payload = metaObj["payload"] as? [String: Any],
                           let metaId = (payload["id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                           !metaId.isEmpty {
                            if metaId != targetSession {
                                metaConflict = true
                                break
                            }
                            sawMatchingMeta = true
                        }
                    }
                    let fallbackOwnerOk = FileManager.default.fileExists(atPath: dbPath)
                        || sawMatchingMeta
                        || (resolvedPath as NSString).lastPathComponent.contains(targetSession)
                    if !metaConflict && fallbackOwnerOk && anchorLine <= lines.count,
                       let data = lines[anchorLine - 1].data(using: .utf8),
                       let row = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       (row["type"] as? String) == "response_item",
                       let payload = row["payload"] as? [String: Any],
                       (payload["type"] as? String) == "message",
                       (payload["role"] as? String) == "user",
                       let parts = payload["content"] as? [[String: Any]] {
                        // 与 Python CodexTargetAdapter._extract_message_text 完全一致：仅拼 input_text 并以 "\n" 连接
                        let txt = parts
                            .filter { ($0["type"] as? String) == "input_text" }
                            .compactMap { $0["text"] as? String }
                            .joined(separator: "\n")
                        if !txt.isEmpty && txt.hasPrefix(marker) && TaskSummaryExtractor.sha256Hex(txt) == expectedSha {
                            recoveredBody = txt
                        }
                    }
                }
            }
        } else if targetAgent == "claude", let anchorLine = binding["anchor"] as? Int, anchorLine >= 1 {
            let claudeDir = ProcessInfo.processInfo.environment["CLAUDE_PROJECTS_DIR"]
                ?? (NSHomeDirectory() as NSString).appendingPathComponent(".claude/projects")
            let resolvedRoot = canonicalPath(claudeDir)
            // 与 Python ClaudeTargetAdapter.bind 一致：优先读 binding["jsonl"]，兼容 binding["transcript"]
            if let path = (binding["jsonl"] as? String) ?? (binding["transcript"] as? String) {
                let resolvedPath = canonicalPath(path)
                let expectedSuffix = "/\(targetSession).jsonl"
                var indexPathConflict = false
                let siblingIdx = ((resolvedPath as NSString).deletingLastPathComponent as NSString)
                    .appendingPathComponent("sessions-index.json")
                if FileManager.default.fileExists(atPath: siblingIdx),
                   let idxData = try? Data(contentsOf: URL(fileURLWithPath: siblingIdx)),
                   let idxObj = try? JSONSerialization.jsonObject(with: idxData) as? [String: Any],
                   let entries = idxObj["entries"] as? [[String: Any]] {
                    for entry in entries {
                        guard (entry["sessionId"] as? String) == targetSession else { continue }
                        if let fp = (entry["fullPath"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                           !fp.isEmpty, canonicalPath(fp) != resolvedPath {
                            indexPathConflict = true
                        }
                        break
                    }
                }
                if !indexPathConflict && resolvedPath.hasPrefix(resolvedRoot + "/") && resolvedPath.hasSuffix(expectedSuffix),
                   let content = try? String(contentsOfFile: resolvedPath, encoding: .utf8) {
                    let lines = splitJSONLLines(content)
                    if anchorLine <= lines.count,
                       let data = lines[anchorLine - 1].data(using: .utf8),
                       let row = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                        let rowSid = ((row["sessionId"] as? String) ?? (row["session_id"] as? String))?
                            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                        if rowSid.isEmpty || rowSid == targetSession {
                            let msg = (row["message"] as? [String: Any]) ?? row
                            let role = (msg["role"] as? String) ?? (row["type"] as? String)
                            if role == "user" {
                                var txt: String? = nil
                                if let s = msg["content"] as? String, !s.isEmpty {
                                    txt = s
                                } else if let blocks = msg["content"] as? [[String: Any]] {
                                    let hasTool = blocks.contains { ($0["type"] as? String) == "tool_use" }
                                    if !hasTool {
                                        let joined = blocks
                                            .filter { ($0["type"] as? String) == "text" }
                                            .compactMap { $0["text"] as? String }
                                            .joined(separator: "\n")
                                        if !joined.isEmpty { txt = joined }
                                    }
                                }
                                if let t = txt, t.hasPrefix(marker) && TaskSummaryExtractor.sha256Hex(t) == expectedSha {
                                    recoveredBody = t
                                }
                            }
                        }
                    }
                }
            }
        }

        let extracted = recoveredBody.flatMap { TaskSummaryExtractor.extract(rawText: $0, sessionTitle: sessionTitle) }
        let res: (display: String?, full: String?) = (extracted?.display, extracted?.full)
        if !transientFailure {
            cacheLock.lock()
            anchorBodyCache[cacheKey] = recoveredBody
            cacheLock.unlock()
        }
        return res
    }

    /// 纯内存缓存读取会话元数据（零 SQLite / 零扫盘，供首屏秒级绘制复用可信缓存）
    private static func cachedSessionMetaOnly(agent: String, sessionId: String) -> (title: String?, archived: Bool) {
        if agent == "cli" {
            return (L10n.t("本机终端 CLI", "Local Terminal CLI"), false)
        }
        if agent == "mcp" {
            return (L10n.t("MCP 协议调用", "MCP Protocol"), false)
        }
        guard !sessionId.isEmpty else { return (nil, false) }
        let langKey = L10n.current.rawValue
        let rootKey = storageRootForAgent(agent)
        let key = "\(langKey):\(agent):\(rootKey):\(sessionId)"
        let lkgKey = "\(agent):\(rootKey):\(sessionId)"
        cacheLock.lock()
        defer { cacheLock.unlock() }
        if let hit = sessionMetaCache[key] {
            if let t = hit.title, !t.isEmpty {
                return (t, hit.archived)
            }
            if let lkg = lastKnownGoodSessionMeta[lkgKey] {
                return (lkg.title, hit.archived)
            }
            return (nil, hit.archived)
        }
        if let lkg = lastKnownGoodSessionMeta[lkgKey] {
            return (lkg.title, lkg.archived)
        }
        return (nil, false)
    }

    /// 批量预热会话标题与归档状态：同库仅打开一次只读 SQLite 连接，并按数据源文件签名避免未变时反复查库、变更时立刻刷新
    private static func prefetchSessionMeta(_ pairs: [(agent: String, sessionId: String)]) {
        guard !pairs.isEmpty else { return }
        let langKey = L10n.current.rawValue
        let now = Date().timeIntervalSince1970
        let env = ProcessInfo.processInfo.environment

        var neededByAgent: [String: Set<String>] = [:]
        var sigByAgent: [String: String] = [:]
        var rootByAgent: [String: String] = [:]

        for (agent, sid) in pairs {
            guard !sid.isEmpty, agent != "cli", agent != "mcp" else { continue }
            let rootKey = rootByAgent[agent] ?? {
                let r = storageRootForAgent(agent)
                rootByAgent[agent] = r
                return r
            }()
            let sig = sigByAgent[agent] ?? {
                let s = sourceSignatureForAgent(agent)
                sigByAgent[agent] = s
                return s
            }()
            let key = "\(langKey):\(agent):\(rootKey):\(sid)"
            cacheLock.lock()
            let hit = sessionMetaCache[key]
            cacheLock.unlock()
            if let h = hit {
                let ttl: TimeInterval = (h.title == nil) ? 2.0 : 15.0
                if h.sourceSig == sig && (now - h.fetchedAt < ttl) {
                    continue
                }
            }
            neededByAgent[agent, default: []].insert(sid)
        }

        // 1) AGY: conversation_summaries.db 单连接批量查
        if let agyIds = neededByAgent["agy"], !agyIds.isEmpty {
            let brain = env["AGY_BRAIN_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity/brain")
            let dbPath = ((brain as NSString).deletingLastPathComponent as NSString).appendingPathComponent("conversation_summaries.db")
            let rootKey = rootByAgent["agy"] ?? storageRootForAgent("agy")
            let sig = sigByAgent["agy"] ?? sourceSignatureForAgent("agy")
            if !FileManager.default.fileExists(atPath: dbPath) {
                cacheLock.lock()
                for sid in agyIds {
                    sessionMetaCache["\(langKey):agy:\(rootKey):\(sid)"] = (nil, false, now, sig)
                }
                cacheLock.unlock()
            } else if let rows = querySQLiteReadOnlyBatch(
                dbPath: dbPath,
                sqlBuilder: { ph in "SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN (\(ph))" },
                ids: Array(agyIds),
                parseRow: { stmt -> (key: String, value: String?)? in
                    guard let idC = sqlite3_column_text(stmt, 0) else { return nil }
                    let sid = String(cString: idC)
                    let title = sqlite3_column_text(stmt, 1).flatMap { sanitizeSingleLineTitle(String(cString: $0), maxLen: 44) }
                    return (sid, (title?.isEmpty == false) ? title : nil)
                }
            ) {
                cacheLock.lock()
                for sid in agyIds {
                    let key = "\(langKey):agy:\(rootKey):\(sid)"
                    let lkgKey = "agy:\(rootKey):\(sid)"
                    if let rowVal = rows[sid] {
                        if let t = rowVal, !t.isEmpty {
                            lastKnownGoodSessionMeta[lkgKey] = (t, false)
                            sessionMetaCache[key] = (t, false, now, sig)
                        } else if lastKnownGoodSessionMeta[lkgKey] == nil {
                            sessionMetaCache[key] = (nil, false, now, sig)
                        }
                    } else {
                        sessionMetaCache[key] = (nil, false, now, sig)
                    }
                }
                cacheLock.unlock()
            }
        }

        // 2) Codex: session_index.jsonl (已按 mtime+size 缓存) + state_5.sqlite 单连接批量查 archived
        if let codexIds = neededByAgent["codex"], !codexIds.isEmpty {
            let codexHome = env["CODEX_HOME"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".codex")
            let indexLoad = loadCodexSessionIndexTitles(codexHome: codexHome)
            let dbPath = (codexHome as NSString).appendingPathComponent("state_5.sqlite")
            let hasDb = FileManager.default.fileExists(atPath: dbPath)
            var archivedMap: [String: Bool]? = [:]
            if hasDb {
                archivedMap = querySQLiteReadOnlyBatch(
                    dbPath: dbPath,
                    sqlBuilder: { ph in "SELECT id, archived FROM threads WHERE id IN (\(ph))" },
                    ids: Array(codexIds)
                ) { stmt in
                    guard let idC = sqlite3_column_text(stmt, 0) else { return nil }
                    return (String(cString: idC), sqlite3_column_int(stmt, 1) != 0)
                }
            }
            let dbBusy = hasDb && (archivedMap == nil)
            let rootKey = rootByAgent["codex"] ?? storageRootForAgent("codex")
            let sig = sigByAgent["codex"] ?? sourceSignatureForAgent("codex")
            let titlesMap: [String: String]?
            let indexTransientEmpty: Bool
            switch indexLoad {
            case .loaded(let m): titlesMap = m; indexTransientEmpty = false
            case .transientEmpty: titlesMap = nil; indexTransientEmpty = true
            case .missing: titlesMap = nil; indexTransientEmpty = false
            }
            cacheLock.lock()
            for sid in codexIds {
                let key = "\(langKey):codex:\(rootKey):\(sid)"
                let lkgKey = "codex:\(rootKey):\(sid)"
                let arch = archivedMap?[sid] ?? false
                if let t = titlesMap?[sid], !t.isEmpty {
                    let effArch = dbBusy ? (lastKnownGoodSessionMeta[lkgKey]?.archived ?? false) : arch
                    lastKnownGoodSessionMeta[lkgKey] = (t, effArch)
                    if !dbBusy {
                        sessionMetaCache[key] = (t, arch, now, sig)
                    }
                } else if !indexTransientEmpty && !dbBusy {
                    sessionMetaCache[key] = (nil, arch, now, sig)
                }
            }
            cacheLock.unlock()
        }

        // 3) ZCode: db.sqlite 单连接批量查 session
        if let zcodeIds = neededByAgent["zcode"], !zcodeIds.isEmpty {
            let dbPath = env["ZCODE_DB_PATH"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".zcode/cli/db/db.sqlite")
            let rootKey = rootByAgent["zcode"] ?? storageRootForAgent("zcode")
            let sig = sigByAgent["zcode"] ?? sourceSignatureForAgent("zcode")
            if !FileManager.default.fileExists(atPath: dbPath) {
                cacheLock.lock()
                for sid in zcodeIds {
                    sessionMetaCache["\(langKey):zcode:\(rootKey):\(sid)"] = (nil, false, now, sig)
                }
                cacheLock.unlock()
            } else if let rows = querySQLiteReadOnlyBatch(
                dbPath: dbPath,
                sqlBuilder: { ph in "SELECT id, title, time_archived, time_deleted FROM session WHERE id IN (\(ph))" },
                ids: Array(zcodeIds),
                parseRow: { stmt -> (key: String, value: (title: String?, archived: Bool))? in
                    guard let idC = sqlite3_column_text(stmt, 0) else { return nil }
                    let sid = String(cString: idC)
                    let archived = sqlite3_column_type(stmt, 2) != SQLITE_NULL || sqlite3_column_type(stmt, 3) != SQLITE_NULL
                    let title = sqlite3_column_text(stmt, 1).flatMap { sanitizeSingleLineTitle(String(cString: $0), maxLen: 44) }
                    return (sid, ((title?.isEmpty == false) ? title : nil, archived))
                }
            ) {
                cacheLock.lock()
                for sid in zcodeIds {
                    let key = "\(langKey):zcode:\(rootKey):\(sid)"
                    let lkgKey = "zcode:\(rootKey):\(sid)"
                    if let r = rows[sid] {
                        if let t = r.title, !t.isEmpty {
                            lastKnownGoodSessionMeta[lkgKey] = (t, r.archived)
                            sessionMetaCache[key] = (t, r.archived, now, sig)
                        } else if lastKnownGoodSessionMeta[lkgKey] == nil {
                            sessionMetaCache[key] = (nil, r.archived, now, sig)
                        }
                    } else {
                        // ZCode 中查不到的会话按已归档处理（与单条 lookupZCodeSession notFoundArchived: true 保持一致）
                        sessionMetaCache[key] = (nil, true, now, sig)
                    }
                }
                cacheLock.unlock()
            }
        }

        // 4) OpenCode: 批量走单条安全回退（通常仅少量会话，且支持 session_v2 -> session 双表）
        if let ocIds = neededByAgent["opencode"], !ocIds.isEmpty {
            for sid in ocIds { _ = lookupSessionMeta(agent: "opencode", sessionId: sid) }
        }

        // 5) Claude: 一次扫描 sessions-index.json 填充全部待查会话
        if let claudeIds = neededByAgent["claude"], !claudeIds.isEmpty {
            let root = env["CLAUDE_PROJECTS_DIR"] ?? (NSHomeDirectory() as NSString).appendingPathComponent(".claude/projects")
            let rootKey = rootByAgent["claude"] ?? storageRootForAgent("claude")
            let sig = sigByAgent["claude"] ?? sourceSignatureForAgent("claude")
            var foundMap: [String: String] = [:]
            let fm = FileManager.default
            if let projects = try? fm.contentsOfDirectory(atPath: root) {
                for proj in projects {
                    if foundMap.count >= claudeIds.count { break }
                    let idxPath = ((root as NSString).appendingPathComponent(proj) as NSString).appendingPathComponent("sessions-index.json")
                    guard fm.fileExists(atPath: idxPath),
                          let data = try? Data(contentsOf: URL(fileURLWithPath: idxPath)),
                          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                          let entries = obj["entries"] as? [[String: Any]] else {
                        continue
                    }
                    for entry in entries {
                        guard let sid = entry["sessionId"] as? String, claudeIds.contains(sid) else { continue }
                        let rawTitle = (entry["customTitle"] as? String) ?? (entry["summary"] as? String)
                        if let r = rawTitle, let clean = sanitizeSingleLineTitle(r, maxLen: 44), !clean.isEmpty {
                            foundMap[sid] = clean
                        }
                    }
                }
            }
            cacheLock.lock()
            for sid in claudeIds {
                let key = "\(langKey):claude:\(rootKey):\(sid)"
                let lkgKey = "claude:\(rootKey):\(sid)"
                if let t = foundMap[sid] {
                    lastKnownGoodSessionMeta[lkgKey] = (t, false)
                    sessionMetaCache[key] = (t, false, now, sig)
                } else {
                    sessionMetaCache[key] = (nil, false, now, sig)
                }
            }
            cacheLock.unlock()
        }
    }

    private static func lookupSessionMeta(agent: String, sessionId: String) -> (title: String?, archived: Bool) {
        if agent == "cli" {
            return (L10n.t("本机终端 CLI", "Local Terminal CLI"), false)
        }
        if agent == "mcp" {
            return (L10n.t("MCP 协议调用", "MCP Protocol"), false)
        }
        guard !sessionId.isEmpty else { return (nil, false) }

        let langKey = L10n.current.rawValue
        let rootKey = storageRootForAgent(agent)
        let key = "\(langKey):\(agent):\(rootKey):\(sessionId)"
        let lkgKey = "\(agent):\(rootKey):\(sessionId)"
        let now = Date().timeIntervalSince1970
        let curSig = sourceSignatureForAgent(agent)

        var lastKnownGood: (title: String, archived: Bool)?
        cacheLock.lock()
        lastKnownGood = lastKnownGoodSessionMeta[lkgKey]
        if let hit = sessionMetaCache[key] {
            let ttl: TimeInterval = (hit.title == nil) ? 2.0 : 15.0
            if hit.sourceSig == curSig && (now - hit.fetchedAt < ttl) {
                cacheLock.unlock()
                return (hit.title, hit.archived)
            }
        }
        cacheLock.unlock()

        let outcome: SessionTitleLookup
        switch agent {
        case "zcode":
            outcome = lookupZCodeSession(sessionId: sessionId, hasLastKnownGood: lastKnownGood != nil)
        case "codex":
            outcome = lookupCodexSession(sessionId: sessionId, lastKnownGood: lastKnownGood)
        case "agy":
            outcome = lookupAGYSessionTitle(sessionId: sessionId, hasLastKnownGood: lastKnownGood != nil)
        case "opencode":
            outcome = lookupOpenCodeSession(sessionId: sessionId, hasLastKnownGood: lastKnownGood != nil)
        case "claude":
            outcome = lookupClaudeSession(sessionId: sessionId)
        default:
            outcome = .unnamed(archived: false)
        }

        switch outcome {
        case .found(let title, let archived, let partial):
            cacheLock.lock()
            lastKnownGoodSessionMeta[lkgKey] = (title, archived)
            if !partial {
                sessionMetaCache[key] = (title, archived, now, curSig)
            }
            cacheLock.unlock()
            return (title, archived)
        case .transientError:
            // 数据库繁忙或短暂空值：保留上一次可信会话名，且不污染短期缓存以便下次刷新立即重试
            if let lkg = lastKnownGood {
                return (lkg.title, lkg.archived)
            }
            return (nil, false)
        case .unnamed(let archived, _):
            cacheLock.lock()
            sessionMetaCache[key] = (nil, archived, now, curSig)
            cacheLock.unlock()
            return (nil, archived)
        }
    }

    private static func lookupZCodeSession(sessionId: String, hasLastKnownGood: Bool = false) -> SessionTitleLookup {
        guard !sessionId.isEmpty else { return .unnamed(archived: false) }
        let dbPath = ProcessInfo.processInfo.environment["ZCODE_DB_PATH"]
            ?? (NSHomeDirectory() as NSString).appendingPathComponent(".zcode/cli/db/db.sqlite")
        guard FileManager.default.fileExists(atPath: dbPath) else { return .unnamed(archived: false) }
        return querySQLiteReadOnly(
            dbPath: dbPath,
            sql: "SELECT title, time_archived, time_deleted FROM session WHERE id = ? LIMIT 1",
            bindId: sessionId,
            notFoundArchived: true
        ) { stmt in
            let archived = sqlite3_column_type(stmt, 1) != SQLITE_NULL || sqlite3_column_type(stmt, 2) != SQLITE_NULL
            if let cstr = sqlite3_column_text(stmt, 0),
               let title = sanitizeSingleLineTitle(String(cString: cstr), maxLen: 44), !title.isEmpty {
                return .found(title: title, archived: archived)
            }
            return hasLastKnownGood ? .transientError : .unnamed(archived: archived)
        }
    }

    /// 纯只读检测内核 worker.lock 是否被活进程持有（macOS XNU 上 F_GETLK 零加锁同时可见 flock 与 fcntl，绝不撞飞启动中的 worker，也绝不创建 worker.lock）
    static func isWorkerLockActive(taskDir: String) -> Bool {
        let lockPath = (taskDir as NSString).appendingPathComponent("worker.lock")
        guard FileManager.default.fileExists(atPath: lockPath) else { return false }
        let fd = Darwin.open(lockPath, O_RDONLY | O_NOFOLLOW)
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }
        var fl = flock(l_start: 0, l_len: 0, l_pid: 0, l_type: Int16(F_WRLCK), l_whence: Int16(SEEK_SET))
        if Darwin.fcntl(fd, F_GETLK, &fl) == 0 {
            return fl.l_type != Int16(F_UNLCK)
        }
        return false
    }

    /// 纯只读计算单条派单的恢复状态、原因与建议动作（与 Python diagnose_task_recovery 语义对齐，绝不写盘）
    static func computeRecoveryDiagnosis(
        obj: [String: Any],
        status: String,
        taskDir: String,
        workerActive: Bool
    ) -> (state: String, reason: String, action: String) {
        let ev = (obj["event"] as? String) ?? ""
        let mode = (obj["mode"] as? String) ?? "desktop"
        let groupId = obj["groupId"] as? String
        if obj["archivedAt"] != nil {
            return ("archived", "task_archived", "none")
        }
        let dStateEarly = (obj["deliveryState"] as? String) ?? ""
        let wStatEarly = (obj["wakeStatus"] as? String) ?? ""
        let rVerEarly = obj["receiptVerified"] as? Bool
        let hasGroupPendingReceipt = (groupId != nil && groupId?.isEmpty == false)
            && rVerEarly == false
            && obj["lastWakeMessage"] != nil
            && (dStateEarly == "queued" || dStateEarly == "submitted_unconfirmed" || wStatEarly == "queued" || wStatEarly == "woken")
        if status == "cancelled" || status == "interrupted" || ((groupId == nil || groupId?.isEmpty == true) && (ev == "cancelled" || ev == "interrupted")) {
            if !hasGroupPendingReceipt {
                return (status == "cancelled" || ev == "cancelled")
                    ? ("terminal_cancelled", "task_cancelled", "none")
                    : ("terminal_interrupted", "user_interrupted", "none")
            }
        }
        if status == "waiting_target" {
            let reason = (obj["waitReason"] as? String)
                ?? (obj["recoveryReason"] as? String)
                ?? "preflight_session_not_matched"
            return ("waiting_target", reason, "wait_target_ready")
        }
        if status == "prepared" {
            return ("not_recoverable", "unconfirmed_task", "confirm_if_dispatched")
        }
        if ["starting", "watching", "working"].contains(status) && workerActive {
            if (obj["recoveryState"] as? String) == "waiting_target" {
                return ("waiting_target", (obj["recoveryReason"] as? String) ?? "target_not_ready", "wait_target_ready")
            }
            if obj["recoveredAt"] != nil {
                return ("recovered_watching", "watcher_resumed", "none")
            }
            return ("healthy_active", "worker_active", "none")
        }
        let dPhase = (obj["deliveryPhase"] as? String) ?? ""
        let hasUnsentMark = (dPhase == "pending_send")
            && obj["sendAttemptedAt"] == nil
            && obj["lastWakeMessage"] == nil
            && obj["receiptBaseline"] == nil
        if mode == "protocol" && ["starting", "working"].contains(status) {
            let resFile = (taskDir as NSString).appendingPathComponent("result.txt")
            if hasUnsentMark && FileManager.default.fileExists(atPath: resFile) {
                return ("pending_delivery", "protocol_result_persisted_unsent", "auto_recover_delivery")
            }
            return ("manual_required", "protocol_worker_lost", "inspect_and_redispatch_manually")
        }
        if mode != "protocol" && ["starting", "watching", "working", "watch_failed", "launch_failed"].contains(status) {
            let binding = obj["binding"] as? [String: Any]
            let hasBinding = (binding != nil && binding?["anchor"] != nil)
            if !hasBinding {
                return ("not_recoverable", "unconfirmed_or_unbound", "confirm_if_dispatched")
            }
            if (obj["returnVia"] as? String) == "inline" {
                return ("healthy_active", "inline_waiting_caller", "read_result")
            }
            if hasUnsentMark {
                return ("pending_delivery", "result_persisted_unsent", "auto_recover_delivery")
            }
            if (obj["recoveryState"] as? String) == "waiting_target" {
                return ("waiting_target", (obj["recoveryReason"] as? String) ?? "target_not_ready", "wait_target_ready")
            }
            if status == "launch_failed" {
                return ("launch_retry_pending", (obj["recoveryReason"] as? String) ?? "launch_failed", "retry_launch")
            }
            return ("needs_watch_recovery", status == "watch_failed" ? "watch_failed" : "watcher_not_running", "auto_resume_watch")
        }
        if status == "sending" {
            if hasUnsentMark {
                return ("pending_delivery", "result_persisted_unsent", "auto_recover_delivery")
            }
            return ("manual_required", "send_interrupted_unconfirmed", "verify_caller_session_or_recheck")
        }
        if status == "barrier_waiting" {
            return ("barrier_waiting", "waiting_group_siblings", "wait_group")
        }
        if (obj["executionIssue"] as? String) == "protocol_worker_lost" {
            return ("manual_required", "protocol_worker_lost", "inspect_and_redispatch_manually")
        }
        let dState = (obj["deliveryState"] as? String) ?? ""
        let rVer = obj["receiptVerified"] as? Bool
        if status == "queued" && rVer == true {
            return ("settled", "completed", "read_result")
        }
        if (status == "queued" && rVer != true) || (dState == "queued" && rVer == false) {
            return ("awaiting_receipt", "queued_awaiting_session_consumption", "recheck_receipt")
        }
        let recReasonCandidate = (obj["receiptDetail"] as? String) ?? (obj["detail"] as? String) ?? (obj["wakeIssue"] as? String) ?? (obj["issue"] as? String)
        let submitObs = obj["submitObserved"] as? Bool
        let autoResend = obj["autoResendAllowed"] as? Bool
        let storedRecState = obj["recoveryState"] as? String
        if L10n.classifyDeliveryFailure(
            status: status,
            deliveryState: dState,
            receiptDetail: recReasonCandidate,
            submitObserved: submitObs,
            autoResendAllowed: autoResend,
            recoveryState: storedRecState
        ) == .unsubmittedResidueReadonly {
            let reason = recReasonCandidate ?? "write_unverified_partial"
            return ("unsubmitted_residue_readonly", reason, "inspect_composer_residue_readonly")
        }
        if dState == "submitted_unconfirmed" || status == "submitted_unconfirmed" || status == "unknown" || (status == "woken" && rVer == false) {
            let reason = (obj["receiptDetail"] as? String) ?? (obj["wakeIssue"] as? String) ?? "delivery_unconfirmed"
            if storedRecState == "unconfirmed_readonly" {
                return ("unconfirmed_readonly", reason, "verify_caller_session_or_recheck")
            }
            return ("manual_required", reason, "verify_caller_session_or_recheck")
        }
        if ["deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash", "not_queued"].contains(status) {
            let reason = (obj["detail"] as? String) ?? (obj["receiptDetail"] as? String) ?? (obj["wakeIssue"] as? String) ?? (obj["issue"] as? String) ?? status
            if mode != "protocol" {
                let binding = obj["binding"] as? [String: Any]
                if binding == nil || binding?["anchor"] == nil {
                    return ("not_recoverable", "unconfirmed_or_unbound", "none")
                }
            }
            let nonRetryableColdSubcodes: Set<String> = [
                "bundle_mismatch", "app_mismatch", "app_bundle_not_found",
                "missing_pid", "missing_launch_proof",
                "launch_timeout", "rpc_response_lost", "rpc_write_partial", "launch_parse_failed",
                "focus_evidence_unverified", "contradictory_launch_state",
                "invalid_window_count", "invalid_action", "invalid_detail", "contradictory_exit_code",
            ]
            let isNonRetryableCold: Bool = {
                if (obj["focusStolen"] as? Bool) == true { return true }
                if let cold = obj["coldStart"] as? [String: Any] {
                    if (cold["focusStolen"] as? Bool) == true || (cold["activationObserved"] as? Bool) == true {
                        return true
                    }
                    if (obj["noFlash"] as? Bool) == true, (cold["ok"] as? Bool) == true,
                       ((cold["focusStolen"] as? Bool) != false || (cold["activationObserved"] as? Bool) != false) {
                        return true
                    }
                    if let cdet = cold["detail"] as? String,
                       cdet.contains("focus_stolen") || cdet.contains("focus_risk")
                        || cdet.contains("focus_unverified") || cdet.contains("focus_evidence_unverified")
                        || nonRetryableColdSubcodes.contains(cdet) {
                        return true
                    }
                }
                if reason.contains("focus_stolen") || reason.contains("focus_risk")
                    || reason.contains("focus_unverified") || reason.contains("focus_evidence_unverified") {
                    return true
                }
                if reason.hasPrefix("cold_start_failed:") {
                    let sub = String(reason.dropFirst("cold_start_failed:".count))
                    if sub.contains("focus_stolen") || sub.contains("focus_risk")
                        || sub.contains("focus_unverified") || sub.contains("focus_evidence_unverified")
                        || nonRetryableColdSubcodes.contains(sub) {
                        return true
                    }
                }
                return false
            }()
            if (obj["autoResendAllowed"] as? Bool) == false || obj["receiptBaseline"] != nil || isNonRetryableCold {
                return ("deferred_manual", reason, "read_result")
            }
            if ["daemon_unavailable", "notification_failed"].contains(reason)
                && obj["sendAttemptedAt"] == nil
                && dState == "deferred"
                && (obj["autoResendAllowed"] as? Bool) == true {
                return ("pending_delivery", reason, "auto_retry_pre_send")
            }
            return ("deferred_retryable", reason, "wake_retry")
        }
        if (obj["returnVia"] as? String) == "inline" && status == "done" {
            if (obj["inlineReturned"] as? Bool) == true && dState == "returned_inline" {
                return ("settled", "returned_inline", "read_result")
            }
            return ("inline_ready", "inline_ready_pending_owner_read", "read_result")
        }
        if obj["recoveredAt"] != nil {
            return ("recovered_settled", (obj["recoveryReason"] as? String) ?? "completed", "read_result")
        }
        return ("settled", "completed", "none")
    }

    /// 轻量只读检查是否存在待自动恢复或待收敛的派单（供 App 定时节拍避免空跑子进程）
    static func hasRecoverableOrWaitingTasks() -> Bool {
        let dir = SynapseConfigStore.dispatchesURL.path
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return false }
        for name in entries {
            guard name.count == 32, name.allSatisfy({ $0.isHexDigit }) else { continue }
            let taskDir = (dir as NSString).appendingPathComponent(name)
            let file = (taskDir as NSString).appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let st = obj["status"] as? String else {
                continue
            }
            if obj["archivedAt"] != nil { continue }
            if ["prepared", "done"].contains(st) { continue }
            if (obj["returnVia"] as? String) == "inline" { continue }
            let hasGrpPending = (obj["groupId"] as? String)?.isEmpty == false
                && (obj["receiptVerified"] as? Bool) == false
                && obj["lastWakeMessage"] != nil
            if ["cancelled", "interrupted"].contains(st) && !hasGrpPending { continue }
            // 中断发送的单任务也可能迟到实收。仅安排只读复核，不触发重发。
            let delivery = obj["deliveryState"] as? String
            if obj["receiptVerified"] as? Bool == false,
               obj["receiptBaseline"] is [String: Any],
               !(obj["lastWakeMessage"] as? String ?? "").isEmpty,
               delivery == "submitted_unconfirmed" || st == "unknown" || st == "woken" || obj["wakeStatus"] as? String == "woken" {
                return true
            }
            let wActive = isWorkerLockActive(taskDir: taskDir)
            let diag = computeRecoveryDiagnosis(obj: obj, status: st, taskDir: taskDir, workerActive: wActive)
            if ["needs_watch_recovery", "waiting_target", "pending_delivery", "pending_finalize", "awaiting_receipt", "recheck_ready", "launch_retry_pending"].contains(diag.state) {
                return true
            }
            if st == "sending" && !wActive { return true }
            if st == "barrier_waiting" { return true }
            if (obj["mode"] as? String) == "protocol" && ["starting", "working"].contains(st) && !wActive {
                return true
            }
        }
        return false
    }

    /// 轻量统计运行中任务数（仅读 task.json 的 status/archivedAt，不读 SQLite 或 transcript，供状态栏即时刷新防卡顿）
    static func countActiveTasks() -> Int {
        let dir = SynapseConfigStore.dispatchesURL.path
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return 0 }
        let activeSet: Set<String> = ["prepared", "waiting_target", "starting", "watching", "working", "sending", "barrier_waiting"]
        var count = 0
        for name in entries {
            let file = ((dir as NSString).appendingPathComponent(name) as NSString).appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                continue
            }
            if obj["archivedAt"] != nil { continue }
            if let st = obj["status"] as? String, activeSet.contains(st) {
                count += 1
            }
        }
        return count
    }

    /// 只读探测活跃 worker 进程及其直接子进程是否处于 SIGSTOP 暂停（T 态）或已退出，绝不修改磁盘记录
    private static func snapshotProcessStates() -> [Int32: (stat: String, children: [Int32])] {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/ps")
        proc.arguments = ["-axo", "pid=,ppid=,stat="]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = Pipe()
        guard (try? proc.run()) != nil else { return [:] }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        guard let text = String(data: data, encoding: .utf8) else { return [:] }
        var stats: [Int32: String] = [:]
        var childrenMap: [Int32: [Int32]] = [:]
        for line in text.split(separator: "\n") {
            let parts = line.split(whereSeparator: { $0.isWhitespace })
            if parts.count >= 3, let pid = Int32(parts[0]), let ppid = Int32(parts[1]) {
                stats[pid] = String(parts[2])
                childrenMap[ppid, default: []].append(pid)
            }
        }
        var out: [Int32: (stat: String, children: [Int32])] = [:]
        for (pid, st) in stats {
            out[pid] = (st, childrenMap[pid] ?? [])
        }
        return out
    }

    static func resolveParticipantDisplayTitle(agent: String, sessionId: String) -> String {
        let meta = lookupSessionMeta(agent: agent, sessionId: sessionId)
        if let t = meta.title, !t.isEmpty { return t }
        let name = agentDisplayName(agent)
        if sessionId.isEmpty { return name }
        let shortId = String(sessionId.prefix(sessionId.hasPrefix("sess_") ? 9 : 8))
        return "\(name) (\(shortId))"
    }

    static func resolveParticipantDisplayTitleCachedOnly(agent: String, sessionId: String) -> String {
        let meta = cachedSessionMetaOnly(agent: agent, sessionId: sessionId)
        if let t = meta.title, !t.isEmpty { return t }
        let name = agentDisplayName(agent)
        if sessionId.isEmpty { return name }
        let shortId = String(sessionId.prefix(sessionId.hasPrefix("sess_") ? 9 : 8))
        return "\(name) (\(shortId))"
    }

    /// 轻量首屏快照：仅读本地 task.json + worker.lock + 已有可信内存缓存（零 SQLite 打开、零十几 MB JSONL 扫描、零 /bin/ps 子进程），毫秒级出有用列表
    static func loadRecentFast(limit: Int = 200) -> [DispatchTaskSummary] {
        return loadRecentInternal(limit: limit, enrichExternal: false)
    }

    /// 完整富化加载：单连接批量查会话标题 + 单次流式扫描旧记录锚点摘要 + 活跃进程态检测
    static func loadRecent(limit: Int = 200) -> [DispatchTaskSummary] {
        return loadRecentInternal(limit: limit, enrichExternal: true)
    }

    private static func loadRecentInternal(limit: Int, enrichExternal: Bool) -> [DispatchTaskSummary] {
        let dir = SynapseConfigStore.dispatchesURL.path
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dir) else { return [] }
        var rawObjs: [(taskDir: String, obj: [String: Any])] = []
        rawObjs.reserveCapacity(entries.count)
        var needProcSnapshot = false
        for name in entries {
            let taskDir = (dir as NSString).appendingPathComponent(name)
            let file = (taskDir as NSString).appendingPathComponent("task.json")
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  obj["task"] is String,
                  obj["callerAgent"] is String,
                  obj["targetAgent"] is String,
                  let status = obj["status"] as? String else {
                continue
            }
            if enrichExternal && ["working", "starting"].contains(status), let pid = obj["pid"] as? Int, pid > 0 {
                needProcSnapshot = true
            }
            rawObjs.append((taskDir, obj))
        }
        let unlimited = (limit <= 0 || limit == Int.max)
        // 先按 updatedAt 裁剪到 limit 再做外部富化，避免为截断掉的旧记录白查 DB 或扫盘；limit <= 0 或 Int.max 表示无上限全量读取
        if !unlimited && rawObjs.count > limit {
            rawObjs.sort { ($0.obj["updatedAt"] as? Int ?? 0) > ($1.obj["updatedAt"] as? Int ?? 0) }
            rawObjs = Array(rawObjs.prefix(limit))
        }

        if enrichExternal {
            var metaPairs: [(agent: String, sessionId: String)] = []
            metaPairs.reserveCapacity(rawObjs.count * 2)
            for (_, obj) in rawObjs {
                let caller = obj["callerAgent"] as? String ?? ""
                let callerSess = obj["callerSession"] as? String ?? ""
                let target = obj["targetAgent"] as? String ?? ""
                let targetSess = obj["targetSession"] as? String ?? ""
                let mode = obj["mode"] as? String ?? "desktop"
                let transport = obj["transport"] as? String
                let isProto = (mode == "protocol" || transport == "cli" || transport == "acp" || transport == "acpx")
                if !(target == "agy" && isProto) && !targetSess.isEmpty {
                    metaPairs.append((target, targetSess))
                }
                if !callerSess.isEmpty {
                    metaPairs.append((caller, callerSess))
                }
            }
            prefetchSessionMeta(metaPairs)
            prefetchAnchorBodies(rawObjs)
        }

        let procStates = (enrichExternal && needProcSnapshot) ? snapshotProcessStates() : [:]

        var out: [DispatchTaskSummary] = []
        out.reserveCapacity(rawObjs.count)
        for (taskDir, obj) in rawObjs {
            guard let task = obj["task"] as? String,
                  let caller = obj["callerAgent"] as? String,
                  let target = obj["targetAgent"] as? String,
                  let status = obj["status"] as? String else {
                continue
            }
            let callerSess = obj["callerSession"] as? String ?? ""
            let session = obj["targetSession"] as? String ?? ""
            let mode = obj["mode"] as? String ?? "desktop"
            let transport = obj["transport"] as? String
            let isProto = (mode == "protocol" || transport == "cli" || transport == "acp" || transport == "acpx")
            let resFile = (taskDir as NSString).appendingPathComponent("result.txt")
            let hasRes = FileManager.default.fileExists(atPath: resFile)
            let targetInfo: (title: String?, archived: Bool)
            if target == "agy" && isProto && !session.isEmpty {
                if enrichExternal {
                    // CLI 独立会话库与桌面库严格区分，不把 CLI 会话混入桌面会话名空间
                    let cliBase = ProcessInfo.processInfo.environment["AGY_CLI_DIR"]
                        ?? (NSHomeDirectory() as NSString).appendingPathComponent(".gemini/antigravity-cli")
                    let cliDb = (cliBase as NSString).appendingPathComponent("conversation_summaries.db")
                    if FileManager.default.fileExists(atPath: cliDb) {
                        let qRes = querySQLiteReadOnly(
                            dbPath: cliDb,
                            sql: "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                            bindId: session
                        ) { stmt in
                            if let c = sqlite3_column_text(stmt, 0),
                               let t = sanitizeSingleLineTitle(String(cString: c), maxLen: 44), !t.isEmpty {
                                return .found(title: t, archived: false)
                            }
                            return .unnamed(archived: false, rowFound: true)
                        }
                        if case .found(let t, let arch, _) = qRes {
                            targetInfo = (t, arch)
                        } else {
                            targetInfo = (nil, false)
                        }
                    } else {
                        targetInfo = (nil, false)
                    }
                } else {
                    targetInfo = (nil, false)
                }
            } else {
                targetInfo = enrichExternal
                    ? lookupSessionMeta(agent: target, sessionId: session)
                    : cachedSessionMetaOnly(agent: target, sessionId: session)
            }
            let callerInfo = enrichExternal
                ? lookupSessionMeta(agent: caller, sessionId: callerSess)
                : cachedSessionMetaOnly(agent: caller, sessionId: callerSess)
            let promptRaw = (obj["prompt"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let explicitTitle = (obj["title"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let storedSummary = (obj["summary"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let storedFull = (obj["summaryFull"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)

            var workSum: String? = nil
            var workFull: String? = nil
            if let et = explicitTitle, !et.isEmpty {
                // 兼容旧记录中 title 被截断而 summaryFull 保留完整安全标题的情况
                let fullCandidate: String
                if let sf = storedFull, sf.count > et.count {
                    fullCandidate = sf
                } else {
                    fullCandidate = et
                }
                if let ex = TaskSummaryExtractor.extract(rawText: nil, explicitTitle: fullCandidate, sessionTitle: targetInfo.title) {
                    workSum = ex.display
                    workFull = ex.full
                }
            } else if let storedCandidate = ((storedFull?.isEmpty == false) ? storedFull : nil) ?? ((storedSummary?.isEmpty == false) ? storedSummary : nil),
                      let ex = TaskSummaryExtractor.extract(rawText: storedCandidate, explicitTitle: nil, sessionTitle: targetInfo.title) {
                workSum = ex.display
                workFull = ex.full
            } else if let pr = promptRaw, !pr.isEmpty,
                      let ex = TaskSummaryExtractor.extract(rawText: pr, sessionTitle: targetInfo.title) {
                workSum = ex.display
                workFull = ex.full
            } else {
                let rec = enrichExternal
                    ? recoverAnchoredSummary(obj: obj, targetAgent: target, targetSession: session, sessionTitle: targetInfo.title)
                    : cachedAnchorSummaryOnly(obj: obj, targetAgent: target, targetSession: session, sessionTitle: targetInfo.title)
                workSum = rec.display
                workFull = rec.full
            }

            let wActive = isWorkerLockActive(taskDir: taskDir)
            let recDiag = computeRecoveryDiagnosis(obj: obj, status: status, taskDir: taskDir, workerActive: wActive)
            let workerPid = (obj["pid"] as? Int).map { Int32($0) }
            var isPaused = false
            var isExited = false
            if enrichExternal && ["working", "starting"].contains(status), let pid = workerPid, pid > 0 {
                if let info = procStates[pid] {
                    if info.stat.contains("T") {
                        isPaused = true
                    } else if info.children.contains(where: { procStates[$0]?.stat.contains("T") == true }) {
                        isPaused = true
                    }
                } else if !wActive {
                    isExited = true
                }
            }

            var item = DispatchTaskSummary(
                task: task,
                mode: mode,
                transport: transport,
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
                deliveryState: obj["deliveryState"] as? String,
                receiptVerified: obj["receiptVerified"] as? Bool,
                recoveryState: recDiag.state,
                recoveryReason: recDiag.reason,
                recoveryAction: recDiag.action,
                recoveredAt: obj["recoveredAt"] as? Int,
                workerActive: wActive,
                workerPid: workerPid,
                isProcessPaused: isPaused,
                isProcessExited: isExited,
                conversationId: obj["conversationId"] as? String,
                messageId: (obj["messageId"] as? String) ?? (obj["dispatchMessageId"] as? String),
                replyToMessageId: obj["replyToMessageId"] as? String,
                updatedAt: obj["updatedAt"] as? Int ?? 0,
                groupId: obj["groupId"] as? String,
                wakeMode: obj["wakeMode"] as? String,
                cwd: obj["cwd"] as? String,
                promptPreview: promptRaw.flatMap { sanitizeSingleLineTitle($0, maxLen: 72) },
                workSummary: workSum,
                workSummaryFull: workFull,
                resultFilePath: hasRes ? resFile : nil,
                receiptDetail: (obj["receiptDetail"] as? String) ?? (obj["detail"] as? String),
                submitObserved: obj["submitObserved"] as? Bool,
                autoResendAllowed: obj["autoResendAllowed"] as? Bool
            )
            if TaskMonitorGrouping.needsAttention(item) {
                item.alertRevision = MonitorAlert.revision(of: obj)
            }
            out.append(item)
        }
        let sorted = out.sorted { $0.updatedAt > $1.updatedAt }
        if unlimited || sorted.count <= limit {
            return sorted
        }
        return Array(sorted.prefix(limit))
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

    /// 标题优先级：真实宿主会话名 > 安全显式任务标题/脱敏工作摘要 > 可区分短 ID 兜底（绝不出现一排同名「单次会话」或泄露原始提示词）
    var displayTargetSessionTitle: String {
        if let t = sessionTitle, !t.isEmpty { return t }
        if let sum = workSummary, !sum.isEmpty { return sum }
        let name = Self.agentDisplayName(targetAgent)
        if !shortTargetSession.isEmpty {
            return L10n.t("\(name) 会话 (\(shortTargetSession))", "\(name) Session (\(shortTargetSession))")
        }
        let shortTask = String(task.prefix(8))
        return L10n.t("\(name) 任务 (#\(shortTask))", "\(name) Task (#\(shortTask))")
    }

    var displayCallerSessionTitle: String {
        if callerAgent == "cli" {
            return L10n.t("本机终端 CLI", "Local Terminal CLI")
        }
        if callerAgent == "mcp" {
            return L10n.t("MCP 协议调用", "MCP Protocol")
        }
        if let t = callerTitle, !t.isEmpty { return t }
        let name = Self.agentDisplayName(callerAgent)
        if shortCallerSession.isEmpty {
            return L10n.t("\(name) 会话", "\(name) Session")
        }
        return L10n.t("\(name) 会话 (\(shortCallerSession))", "\(name) Session (\(shortCallerSession))")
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

    var isMessage: Bool {
        mode == "send" || task.hasPrefix("send-")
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
        if isProcessPaused || isProcessExited { return false }
        return ["prepared", "waiting_target", "starting", "watching", "working", "sending", "barrier_waiting"].contains(status)
    }

    var isWarning: Bool {
        if isProcessPaused || isProcessExited { return true }
        return [
            "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
            "unsubmitted_residue", "write_unverified", "residue_readonly", "submitted_unconfirmed",
            "route_blocked", "interrupted", "needs_input", "unknown", "unconfirmed",
        ].contains(status)
    }

    var isFinished: Bool {
        !isActive && !isWarning
    }

    var statusLabel: String {
        L10n.taskStatusLabel(
            status: status,
            deliveryState: deliveryState,
            receiptVerified: receiptVerified,
            receiptDetail: receiptDetail,
            submitObserved: submitObserved,
            autoResendAllowed: autoResendAllowed,
            recoveryState: recoveryState,
            isProcessPaused: isProcessPaused,
            isProcessExited: isProcessExited
        )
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

    var displayRecoveryLine: String? {
        guard let st = recoveryState else { return nil }
        let notable: Set<String> = [
            "recovered_watching", "waiting_target", "needs_watch_recovery", "pending_delivery",
            "pending_finalize", "awaiting_receipt", "recheck_ready", "manual_required",
            "unsubmitted_residue_readonly", "unconfirmed_readonly",
            "deferred_retryable", "deferred_manual", "launch_retry_pending",
        ]
        guard notable.contains(st) else { return nil }
        let stText = L10n.recoveryStateLabel(st)
        let rText = recoveryReason.map { L10n.recoveryReasonLabel($0) } ?? ""
        return rText.isEmpty ? stText : "\(stText) · \(rText)"
    }

    var displayRecoveryTooltip: String? {
        guard let line = displayRecoveryLine else { return nil }
        let actText = recoveryAction.map { L10n.recoveryActionLabel($0) } ?? ""
        return actText.isEmpty ? line : "\(line)\n\(actText)"
    }
}

// MARK: - 按需只读任务与对话消息详情模型及核验加载器

enum TaskDetailVerificationStatus: String, Equatable {
    case verified       // 归属匹配且存在已核验结果（有哈希时 SHA-256 严格一致）
    case summaryOnly    // 无独立结果文件，仅显示安全摘要/状态
    case hashMismatch   // 结果文件 SHA-256 与 task.json 登记不一致，拒绝展示未核验正文
    case missing        // 任务目录或结果文件缺失
    case aclDenied      // 对话参与方或归属不匹配，拒绝展示
    case taskMismatch   // task.json 内 task 字段与请求的 taskId 不一致，防串单
    case unavailable    // 无法验证（如未绑定外部会话或无结果记录）
}

struct DispatchTaskDetail {
    let taskId: String
    let requestToken: UInt64
    let isConversationMessageOnly: Bool
    let mode: String
    let transport: String?
    let callerAgent: String
    let callerSession: String
    let targetAgent: String
    let targetSession: String
    let conversationId: String?
    let messageId: String?
    let replyToMessageId: String?
    let instructionText: String          // 已脱敏真实指令或安全摘要（无密钥泄露）
    let instructionSource: String        // "prompt" | "summary" | "missing"
    let executionStatus: String          // 执行状态（status）
    let executionEvent: String?          // 执行事件（event）
    let deliveryState: String            // 投递状态（deliveryState / status 回退）
    let wakeChannel: String?
    let receiptVerified: Bool
    let receiptDetail: String?
    let resultText: String?              // 仅在严格核验通过后返回，长文不截断；缺失/失配/越权时为 nil
    let resultVerification: TaskDetailVerificationStatus
    let verificationNote: String?        // 缺失、哈希失配、ACL 拒绝或无法验证时的清晰说明
    let errorReason: String?             // 明确错误/退避/恢复/guidance 原因
    let createdAt: Int
    let updatedAt: Int
    let archivedAt: Int?
    let canPreciseJumpToTask: Bool       // 桌面 App 仅能切到会话窗口，此值为 false，禁止冒称精确定位到具体任务
    var submitObserved: Bool? = nil
    var autoResendAllowed: Bool? = nil
    var recoveryState: String? = nil
}

extension DispatchTaskSummary {
    private static func detailNonEmpty(_ raw: Any?) -> String? {
        guard let s = raw as? String else { return nil }
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : t
    }

    private static func detailIsValidSha256Hex(_ value: String) -> Bool {
        guard value.count == 64 else { return false }
        for scalar in value.unicodeScalars {
            let v = scalar.value
            let isHex = (v >= 48 && v <= 57) || (v >= 97 && v <= 102)
            if !isHex { return false }
        }
        return true
    }

    private static func detailIsPathInside(_ fileURL: URL, directory: URL) -> Bool {
        let dirCanon = URL(fileURLWithPath: directory.path).resolvingSymlinksInPath().standardizedFileURL.path
        let fileCanon = URL(fileURLWithPath: fileURL.path).resolvingSymlinksInPath().standardizedFileURL.path
        return fileCanon.hasPrefix(dirCanon + "/")
    }

    private static func detailStripSynapseMarker(_ raw: String) -> String {
        var text = raw.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
        if let re = try? NSRegularExpression(pattern: "^\\s*\\[synapse:[0-9a-fA-F]{16,64}\\]\\s*", options: []) {
            let range = NSRange(text.startIndex..., in: text)
            text = re.stringByReplacingMatches(in: text, options: [], range: range, withTemplate: "")
        }
        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func detailMatchesParticipant(
        agent: String,
        session: String,
        in participants: [ConversationParticipant]
    ) -> Bool {
        let ag = agent.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let sess = session.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ag.isEmpty else { return false }
        return participants.contains { p in
            p.agent.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == ag
                && p.session.trimmingCharacters(in: .whitespacesAndNewlines) == sess
        }
    }

    private static func detailCollectErrorReason(
        obj: [String: Any],
        status: String,
        taskDir: String,
        receiptVerified: Bool
    ) -> String? {
        var reasons: [String] = []
        func appendUnique(_ raw: String?) {
            guard let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else { return }
            let redacted = TaskSummaryExtractor.redactSensitive(s)
            guard !redacted.isEmpty, !reasons.contains(redacted) else { return }
            reasons.append(redacted)
        }
        appendUnique(detailNonEmpty(obj["executionIssue"]))
        appendUnique(detailNonEmpty(obj["issue"]))
        appendUnique(detailNonEmpty(obj["wakeIssue"]))
        appendUnique(detailNonEmpty(obj["guidance"]))
        if let cold = obj["coldStart"] as? [String: Any] {
            appendUnique(detailNonEmpty(cold["guidance"]))
            appendUnique(detailNonEmpty(cold["detail"]))
        }
        appendUnique(detailNonEmpty(obj["detail"]))
        let notableErrStatuses: Set<String> = [
            "error", "watch_failed", "launch_failed", "route_blocked", "not_queued",
            "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash",
            "unsubmitted_residue", "write_unverified", "residue_readonly", "submitted_unconfirmed",
            "interrupted", "needs_input", "unknown", "unconfirmed",
        ]
        let ds = detailNonEmpty(obj["deliveryState"]) ?? ""
        if notableErrStatuses.contains(status) || !receiptVerified && ["deferred", "rejected", "submitted_unconfirmed", "unsubmitted_residue", "error"].contains(ds) {
            if let rd = detailNonEmpty(obj["receiptDetail"]),
               !["completed", "task_confirmed_bound", "returned_inline_to_waiting_request"].contains(rd) {
                appendUnique(rd)
            }
        }
        let diag = computeRecoveryDiagnosis(
            obj: obj,
            status: status,
            taskDir: taskDir,
            workerActive: isWorkerLockActive(taskDir: taskDir)
        )
        let diagErrStates: Set<String> = [
            "manual_required", "unsubmitted_residue_readonly", "unconfirmed_readonly",
            "deferred_retryable", "deferred_manual",
            "needs_watch_recovery", "launch_retry_pending", "waiting_target", "pending_delivery",
        ]
        if diagErrStates.contains(diag.state) {
            let localized = L10n.recoveryReasonLabel(diag.reason)
            if !reasons.contains(diag.reason) {
                appendUnique(localized)
            }
        }
        return reasons.isEmpty ? nil : reasons.joined(separator: "\n")
    }

    /// 桌面任务只存终答的位置和摘要。展开时只取监听器已经确认的这一对消息，
    /// 不复制转录、不按“最后一条回复”猜测，也不消费发起方的领取状态。
    private static func verifiedAGYReply(_ task: [String: Any], session: String, replyHash: String) -> String? {
        guard let id = task["task"] as? String,
              let uuid = UUID(uuidString: session), uuid.uuidString.lowercased() == session,
              task["event"] as? String == "stop", task["executionIssue"] == nil || task["executionIssue"] is NSNull,
              let binding = task["binding"] as? [String: Any],
              let anchor = binding["anchor"] as? Int, anchor >= 0,
              let reply = task["replySequence"] as? Int, reply > anchor,
              let requestHash = task["sha256"] as? String, detailIsValidSha256Hex(requestHash),
              let marker = task["marker"] as? String, marker == "[synapse:\(id)]\n\n",
              let path = binding["transcript"] as? String else { return nil }
        let brain = ProcessInfo.processInfo.environment["AGY_BRAIN_DIR"]
            ?? NSHomeDirectory() + "/.gemini/antigravity/brain"
        let expected = canonicalPath(brain) + "/\(session)/.system_generated/logs/transcript_full.jsonl"
        guard path == expected, canonicalPath(path) == expected else { return nil }
        var st = stat()
        guard lstat(path, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG, st.st_nlink == 1 else { return nil }
        let before = fileStatSignature(path)
        var found = false, invalid = false, callbacks = ""
        var result: String?
        let requestStep = String(anchor), resultStep = String(reply)
        let scanned = streamFileLines(path) { _, ptr, length in
            // 大会话只解析候选锚点和这一轮。后续用户消息或独立系统请求不能替换已核验的终答。
            guard length > 0 else { return true }
            if !found && (strstr(ptr, "\"step_index\"") == nil ||
                          (strstr(ptr, requestStep) == nil && strstr(ptr, resultStep) == nil)) { return true }
            guard let row = try? JSONSerialization.jsonObject(with: Data(bytes: ptr, count: length)) as? [String: Any],
                  let step = row["step_index"] as? Int else { invalid = true; return false }
            let kind = row["type"] as? String
            if step != anchor && step != reply {
                guard found else { return true }
                if result != nil {
                    if kind == "USER_INPUT" || kind == "SYSTEM_MESSAGE" { return false }
                    if ["PLANNER_RESPONSE", "ERROR_MESSAGE", "GENERIC", "TOOL_CALL", "TOOL_RESULT", "CHECKPOINT"].contains(kind ?? "") {
                        invalid = true
                        return false
                    }
                    return true
                }
                if kind == "USER_INPUT" || step <= anchor || step >= reply { invalid = true; return false }
                if kind == "SYSTEM_MESSAGE" {
                    guard let text = row["content"] as? String else { invalid = true; return false }
                    callbacks += "\(step):\(TaskSummaryExtractor.sha256Hex(text))\n"
                }
                return true
            }
            guard row["status"] as? String == "DONE",
                  row["error"] == nil || row["error"] is NSNull || row["error"] as? String == "",
                  let raw = row["content"] as? String else { invalid = true; return false }
            let body = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            if step == anchor {
                guard !found, kind == "USER_INPUT", row["source"] as? String == "USER_EXPLICIT",
                      row["media"] == nil || row["media"] is NSNull || (row["media"] as? [Any])?.isEmpty == true,
                      body.hasPrefix("<USER_REQUEST>"),
                      body.components(separatedBy: "<USER_REQUEST>").count == 2,
                      body.components(separatedBy: "</USER_REQUEST>").count == 2,
                      let end = body.range(of: "</USER_REQUEST>") else { invalid = true; return false }
                let request = stripOneWrappingNewline(String(body[..<end.lowerBound].dropFirst("<USER_REQUEST>".count)))
                found = request.hasPrefix(marker) && TaskSummaryExtractor.sha256Hex(request) == requestHash
                return found
            }
            let callbackHash = callbacks.isEmpty ? "" : TaskSummaryExtractor.sha256Hex(callbacks)
            guard found, result == nil, kind == "PLANNER_RESPONSE", row["source"] as? String == "MODEL",
                  callbackHash == (task["callbackSha256"] as? String ?? ""),
                  row["tool_calls"] == nil || row["tool_calls"] is NSNull || (row["tool_calls"] as? [Any])?.isEmpty == true,
                  !body.isEmpty, TaskSummaryExtractor.sha256Hex(body) == replyHash else { invalid = true; return false }
            result = body
            return true
        }
        guard scanned, !invalid, found, before == fileStatSignature(path) else { return nil }
        return result
    }

    /// 纯只读按需加载单条任务详情：
    /// - 严格校验 taskId 安全路径与 task.json 内 task == taskId；
    /// - 若传 expectedConversationId / expectedParticipants，严格校验归属与 ACL；
    /// - 绝不写盘、绝不消费 inlineReturned、绝不改通知/已读/归档、绝不调外部 App/CLI、绝不读取未派单的外部会话；
    /// - 读取 prompt/result 时做脱敏与哈希核验（如 task.json 记有 sha256/resultSha256/replySha256），不匹配绝不展示。
    static func loadTaskDetailReadOnly(
        taskId: String,
        requestToken: UInt64 = 0,
        expectedConversationId: String? = nil,
        expectedParticipants: [ConversationParticipant]? = nil
    ) -> DispatchTaskDetail {
        func makeRejected(
            status: String = "error",
            verification: TaskDetailVerificationStatus,
            note: String,
            mode: String = "desktop",
            transport: String? = nil,
            callerAgent: String = "",
            callerSession: String = "",
            targetAgent: String = "",
            targetSession: String = "",
            conversationId: String? = nil,
            messageId: String? = nil,
            replyToMessageId: String? = nil,
            createdAt: Int = 0,
            updatedAt: Int = 0,
            archivedAt: Int? = nil
        ) -> DispatchTaskDetail {
            DispatchTaskDetail(
                taskId: taskId,
                requestToken: requestToken,
                isConversationMessageOnly: false,
                mode: mode,
                transport: transport,
                callerAgent: callerAgent,
                callerSession: callerSession,
                targetAgent: targetAgent,
                targetSession: targetSession,
                conversationId: conversationId,
                messageId: messageId,
                replyToMessageId: replyToMessageId,
                instructionText: "",
                instructionSource: "missing",
                executionStatus: status,
                executionEvent: nil,
                deliveryState: status,
                wakeChannel: nil,
                receiptVerified: false,
                receiptDetail: nil,
                resultText: nil,
                resultVerification: verification,
                verificationNote: note,
                errorReason: nil,
                createdAt: createdAt,
                updatedAt: updatedAt,
                archivedAt: archivedAt,
                canPreciseJumpToTask: false
            )
        }

        guard SynapseConfigStore.isSafeTaskId(taskId) else {
            return makeRejected(
                status: "invalid",
                verification: .taskMismatch,
                note: L10n.t("非法任务 ID 格式，已拒绝读取以防路径穿越", "Invalid task ID format; read blocked to prevent path traversal")
            )
        }

        let dispatchesRoot = SynapseConfigStore.dispatchesURL
        let taskDir = dispatchesRoot.appendingPathComponent(taskId)
        let taskFile = taskDir.appendingPathComponent("task.json")
        let fm = FileManager.default

        guard fm.fileExists(atPath: taskFile.path) else {
            return makeRejected(
                status: "missing",
                verification: .missing,
                note: L10n.t("未找到该任务的本地记录（task.json 缺失）", "Local task record not found (task.json missing)")
            )
        }
        guard detailIsPathInside(taskDir, directory: dispatchesRoot),
              detailIsPathInside(taskFile, directory: taskDir) else {
            return makeRejected(
                status: "invalid",
                verification: .aclDenied,
                note: L10n.t("任务记录路径越界或指向外部符号链接，已拒绝读取", "Task record path escapes dispatch directory; read blocked")
            )
        }
        guard let rawData = try? Data(contentsOf: taskFile),
              let obj = try? JSONSerialization.jsonObject(with: rawData) as? [String: Any] else {
            return makeRejected(
                status: "corrupt",
                verification: .unavailable,
                note: L10n.t("任务记录无法解析（task.json 格式异常）", "Task record could not be parsed (malformed task.json)")
            )
        }

        // 防串单校验：task.json 内 task 字段必须与请求的 taskId 严格一致
        let recordedTask = detailNonEmpty(obj["task"]) ?? ""
        guard recordedTask == taskId else {
            return makeRejected(
                status: "mismatch",
                verification: .taskMismatch,
                note: L10n.t("任务身份校验失败：task.json 内 task 字段与请求 ID 不一致，已拒绝展示以防串单", "Task identity mismatch: task.json task field does not match requested ID; display blocked")
            )
        }

        let mode = detailNonEmpty(obj["mode"]) ?? "desktop"
        let transport = detailNonEmpty(obj["transport"])
        let callerAgent = (obj["callerAgent"] as? String) ?? ""
        let callerSession = (obj["callerSession"] as? String) ?? ""
        let targetAgent = (obj["targetAgent"] as? String) ?? ""
        let targetSession = (obj["targetSession"] as? String) ?? ""
        let conversationId = detailNonEmpty(obj["conversationId"])
        let messageId = detailNonEmpty(obj["messageId"]) ?? detailNonEmpty(obj["dispatchMessageId"])
        let replyToMessageId = detailNonEmpty(obj["replyToMessageId"])
        let executionStatus = detailNonEmpty(obj["status"]) ?? "unknown"
        let executionEvent = detailNonEmpty(obj["event"])
        let deliveryState = detailNonEmpty(obj["deliveryState"]) ?? executionStatus
        let wakeChannel = detailNonEmpty(obj["wakeChannel"]) ?? detailNonEmpty(obj["wakeMode"])
        let receiptVerified = (obj["receiptVerified"] as? Bool) ?? false
        let receiptDetail = detailNonEmpty(obj["receiptDetail"]) ?? detailNonEmpty(obj["detail"])
        let submitObserved = obj["submitObserved"] as? Bool
        let autoResendAllowed = obj["autoResendAllowed"] as? Bool
        let recoveryState = detailNonEmpty(obj["recoveryState"])
        let createdAt = SynapseConfigStore.optionalInt(obj["createdAt"]) ?? 0
        let updatedAt = SynapseConfigStore.optionalInt(obj["updatedAt"]) ?? createdAt
        let archivedAt = SynapseConfigStore.optionalInt(obj["archivedAt"])

        // 对话归属与参与方 ACL 校验
        if let expCid = expectedConversationId?.trimmingCharacters(in: .whitespacesAndNewlines), !expCid.isEmpty {
            guard conversationId == expCid else {
                return makeRejected(
                    status: executionStatus,
                    verification: .aclDenied,
                    note: L10n.t("对话归属校验失败：任务不属于当前对话，已拒绝展示", "Conversation ownership mismatch: task does not belong to this conversation; display blocked"),
                    mode: mode,
                    transport: transport,
                    callerAgent: callerAgent,
                    callerSession: callerSession,
                    targetAgent: targetAgent,
                    targetSession: targetSession,
                    conversationId: conversationId,
                    messageId: messageId,
                    replyToMessageId: replyToMessageId,
                    createdAt: createdAt,
                    updatedAt: updatedAt,
                    archivedAt: archivedAt
                )
            }
        }
        if let expParts = expectedParticipants, !expParts.isEmpty {
            let callerOk = detailMatchesParticipant(agent: callerAgent, session: callerSession, in: expParts)
            let targetOk = detailMatchesParticipant(agent: targetAgent, session: targetSession, in: expParts)
            guard callerOk && targetOk else {
                return makeRejected(
                    status: executionStatus,
                    verification: .aclDenied,
                    note: L10n.t("对话参与方 ACL 校验失败：任务端点不在对话参与方列表中，已拒绝展示", "Conversation participant ACL denied: task endpoints are not participants; display blocked"),
                    mode: mode,
                    transport: transport,
                    callerAgent: callerAgent,
                    callerSession: callerSession,
                    targetAgent: targetAgent,
                    targetSession: targetSession,
                    conversationId: conversationId,
                    messageId: messageId,
                    replyToMessageId: replyToMessageId,
                    createdAt: createdAt,
                    updatedAt: updatedAt,
                    archivedAt: archivedAt
                )
            }
        }

        // 读取真实指令或安全摘要（纯只读 + 强制脱敏）
        var instructionText = ""
        var instructionSource = "missing"
        let promptFile = taskDir.appendingPathComponent("prompt.txt")
        if fm.fileExists(atPath: promptFile.path),
           detailIsPathInside(promptFile, directory: taskDir),
           let rawPromptFile = try? String(contentsOf: promptFile, encoding: .utf8) {
            let stripped = detailStripSynapseMarker(rawPromptFile)
            if !stripped.isEmpty {
                instructionText = TaskSummaryExtractor.redactSensitive(stripped)
                instructionSource = "prompt"
            }
        }
        if instructionSource == "missing", let rawPromptField = detailNonEmpty(obj["prompt"]) {
            let stripped = detailStripSynapseMarker(rawPromptField)
            if !stripped.isEmpty {
                instructionText = TaskSummaryExtractor.redactSensitive(stripped)
                instructionSource = "prompt"
            }
        }
        if instructionSource == "missing" {
            let fallbackSummary = detailNonEmpty(obj["summaryFull"])
                ?? detailNonEmpty(obj["title"])
                ?? detailNonEmpty(obj["summary"])
            if let s = fallbackSummary {
                let redacted = TaskSummaryExtractor.redactSensitive(s)
                if !redacted.isEmpty {
                    instructionText = redacted
                    instructionSource = "summary"
                }
            }
        }

        let errorReason = detailCollectErrorReason(
            obj: obj,
            status: executionStatus,
            taskDir: taskDir.path,
            receiptVerified: receiptVerified
        )

        // 读取并核验结果正文（result.txt 优先，其次 result.json）；绝不截断合法长文，失配绝不展示
        let hasResultShaKey = (obj["resultSha256"] != nil && !(obj["resultSha256"] is NSNull))
        let hasReplyShaKey = (obj["replySha256"] != nil && !(obj["replySha256"] is NSNull))
        let rawExpectedSha: String?
        if hasResultShaKey {
            rawExpectedSha = detailNonEmpty(obj["resultSha256"])?.lowercased()
        } else if hasReplyShaKey {
            rawExpectedSha = detailNonEmpty(obj["replySha256"])?.lowercased()
        } else {
            rawExpectedSha = nil
        }
        let expectsHash = hasResultShaKey || hasReplyShaKey
        let validExpectedSha = rawExpectedSha.flatMap { detailIsValidSha256Hex($0) ? $0 : nil }

        let resultTxtFile = taskDir.appendingPathComponent("result.txt")
        let resultJsonFile = taskDir.appendingPathComponent("result.json")

        var resultText: String? = nil
        var resultVerification: TaskDetailVerificationStatus = .summaryOnly
        var verificationNote: String? = nil

        if fm.fileExists(atPath: resultTxtFile.path) {
            if !detailIsPathInside(resultTxtFile, directory: taskDir) {
                resultVerification = .aclDenied
                verificationNote = L10n.t("结果文件路径越界，已拒绝读取", "Result file path escapes task directory; read blocked")
            } else if let rawData = try? Data(contentsOf: resultTxtFile),
                      let rawText = String(data: rawData, encoding: .utf8) {
                if expectsHash {
                    let actualSha = TaskSummaryExtractor.sha256Hex(rawText)
                    if let exp = validExpectedSha, actualSha == exp {
                        resultText = TaskSummaryExtractor.redactSensitive(rawText)
                        resultVerification = .verified
                        verificationNote = nil
                    } else {
                        resultText = nil
                        resultVerification = .hashMismatch
                        verificationNote = L10n.t("结果文件 SHA-256 校验不一致，已拒绝展示未核验正文", "Result file SHA-256 mismatch; unverified content blocked")
                    }
                } else {
                    resultText = TaskSummaryExtractor.redactSensitive(rawText)
                    resultVerification = .verified
                    verificationNote = nil
                }
            } else {
                resultVerification = .unavailable
                verificationNote = L10n.t("结果文件不可读或非有效 UTF-8 文本", "Result file is unreadable or invalid UTF-8")
            }
        } else if fm.fileExists(atPath: resultJsonFile.path) {
            if !detailIsPathInside(resultJsonFile, directory: taskDir) {
                resultVerification = .aclDenied
                verificationNote = L10n.t("结果 JSON 路径越界，已拒绝读取", "Result JSON path escapes task directory; read blocked")
            } else if let rawData = try? Data(contentsOf: resultJsonFile),
                      let rObj = try? JSONSerialization.jsonObject(with: rawData) as? [String: Any] {
                if let rTask = detailNonEmpty(rObj["task"]), rTask != taskId {
                    resultText = nil
                    resultVerification = .taskMismatch
                    verificationNote = L10n.t("result.json 内 task 字段与请求 ID 不一致，已拒绝展示以防串单", "result.json task field mismatches requested ID; display blocked")
                } else {
                    let extractedRaw = (rObj["text"] as? String)
                        ?? (rObj["result"] as? String)
                        ?? (rObj["output"] as? String)
                        ?? (rObj["content"] as? String)
                    if expectsHash {
                        if let rawText = extractedRaw,
                           let exp = validExpectedSha,
                           TaskSummaryExtractor.sha256Hex(rawText) == exp {
                            resultText = TaskSummaryExtractor.redactSensitive(rawText)
                            resultVerification = .verified
                            verificationNote = nil
                        } else {
                            resultText = nil
                            resultVerification = .hashMismatch
                            verificationNote = L10n.t("result.json 内容 SHA-256 校验不一致，已拒绝展示未核验正文", "result.json SHA-256 mismatch; unverified content blocked")
                        }
                    } else if let rawText = extractedRaw {
                        resultText = TaskSummaryExtractor.redactSensitive(rawText)
                        resultVerification = .verified
                        verificationNote = nil
                    } else {
                        resultVerification = .unavailable
                        verificationNote = L10n.t("result.json 中未包含可展示的结果正文", "result.json contains no displayable result text")
                    }
                }
            } else {
                resultVerification = .unavailable
                verificationNote = L10n.t("result.json 无法解析", "result.json could not be parsed")
            }
        } else {
            // 无独立结果文件（result.txt / result.json 均不存在）
            if hasResultShaKey {
                resultVerification = .missing
                verificationNote = L10n.t("任务已登记结果哈希，但本地结果文件（result.txt）缺失", "Task recorded a result hash, but local result file (result.txt) is missing")
            } else if mode == "protocol" && ["done", "woken", "queued", "notified"].contains(executionStatus) {
                resultVerification = .missing
                verificationNote = L10n.t("协议任务已结束，但本地结果文件（result.txt）缺失", "Protocol task finished, but local result file (result.txt) is missing")
            } else if mode != "protocol"
                        && ((obj["binding"] as? [String: Any])?["anchor"] == nil)
                        && instructionSource == "missing" {
                resultVerification = .unavailable
                verificationNote = L10n.t("任务尚未绑定外部会话且无结果记录，无法验证", "Task is unbound and has no result record; cannot verify")
            } else if hasReplyShaKey, targetAgent == "agy", mode == "desktop", executionEvent == "stop",
                      !["cancelled", "error", "interrupted"].contains(executionStatus) {
                if let hash = validExpectedSha, let reply = verifiedAGYReply(obj, session: targetSession, replyHash: hash) {
                    resultText = TaskSummaryExtractor.redactSensitive(reply)
                    resultVerification = .verified
                } else {
                    resultVerification = .unavailable
                    verificationNote = L10n.t("无法核对原会话和这次回复，已隐藏正文。", "Could not verify this reply in the original conversation. Text hidden.")
                }
            } else if hasReplyShaKey {
                resultVerification = .summaryOnly
                verificationNote = L10n.t("结果保留在目标会话中（已登记哈希），当前仅展示脱敏摘要与状态", "Reply resides in target session (hash recorded); showing redacted summary and status only")
            } else {
                resultVerification = .summaryOnly
                verificationNote = L10n.t("无独立结果文件，当前仅展示脱敏摘要与状态", "No standalone result file; showing redacted summary and status only")
            }
        }

        return DispatchTaskDetail(
            taskId: taskId,
            requestToken: requestToken,
            isConversationMessageOnly: false,
            mode: mode,
            transport: transport,
            callerAgent: callerAgent,
            callerSession: callerSession,
            targetAgent: targetAgent,
            targetSession: targetSession,
            conversationId: conversationId,
            messageId: messageId,
            replyToMessageId: replyToMessageId,
            instructionText: instructionText,
            instructionSource: instructionSource,
            executionStatus: executionStatus,
            executionEvent: executionEvent,
            deliveryState: deliveryState,
            wakeChannel: wakeChannel,
            receiptVerified: receiptVerified,
            receiptDetail: receiptDetail,
            resultText: resultText,
            resultVerification: resultVerification,
            verificationNote: verificationNote,
            errorReason: errorReason,
            createdAt: createdAt,
            updatedAt: updatedAt,
            archivedAt: archivedAt,
            canPreciseJumpToTask: false,
            submitObserved: submitObserved,
            autoResendAllowed: autoResendAllowed,
            recoveryState: recoveryState
        )
    }
}

extension ConversationRecord {
    private static func participantMatches(
        agent: String,
        session: String,
        in participants: [ConversationParticipant]
    ) -> Bool {
        let ag = agent.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let sess = session.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ag.isEmpty else { return false }
        return participants.contains { p in
            p.agent.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == ag
                && p.session.trimmingCharacters(in: .whitespacesAndNewlines) == sess
        }
    }

    /// 纯只读按需加载对话消息详情：若消息关联 taskId，经归属与参与方 ACL 校验后加载对应任务详情；否则基于消息本身构造只读详情。
    static func loadMessageDetailReadOnly(
        conversation: ConversationRecord,
        message: ConversationMessageRecord,
        requestToken: UInt64 = 0
    ) -> DispatchTaskDetail {
        let cleanTaskId = message.taskId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let hasTask = (cleanTaskId?.isEmpty == false)

        // 先校验消息归属与参与方 ACL
        let convMatch = message.conversationId.trimmingCharacters(in: .whitespacesAndNewlines) == conversation.conversationId
        let partsOk: Bool
        if conversation.participants.isEmpty {
            partsOk = true
        } else {
            partsOk = participantMatches(agent: message.fromAgent, session: message.fromSession, in: conversation.participants)
                && participantMatches(agent: message.toAgent, session: message.toSession, in: conversation.participants)
        }
        guard convMatch && partsOk else {
            return DispatchTaskDetail(
                taskId: hasTask ? cleanTaskId! : message.messageId,
                requestToken: requestToken,
                isConversationMessageOnly: !hasTask,
                mode: message.kind,
                transport: nil,
                callerAgent: message.fromAgent,
                callerSession: message.fromSession,
                targetAgent: message.toAgent,
                targetSession: message.toSession,
                conversationId: conversation.conversationId,
                messageId: message.messageId,
                replyToMessageId: message.replyToMessageId,
                instructionText: "",
                instructionSource: "missing",
                executionStatus: message.status,
                executionEvent: nil,
                deliveryState: message.deliveryState,
                wakeChannel: message.wakeChannel.isEmpty ? nil : message.wakeChannel,
                receiptVerified: false,
                receiptDetail: nil,
                resultText: nil,
                resultVerification: .aclDenied,
                verificationNote: L10n.t("对话归属或参与方 ACL 校验失败，已拒绝展示", "Conversation ownership or participant ACL check failed; display blocked"),
                errorReason: nil,
                createdAt: message.createdAt,
                updatedAt: message.updatedAt,
                archivedAt: message.archivedAt ?? conversation.archivedAt,
                canPreciseJumpToTask: false
            )
        }

        if let tid = cleanTaskId, !tid.isEmpty {
            let detail = DispatchTaskSummary.loadTaskDetailReadOnly(
                taskId: tid,
                requestToken: requestToken,
                expectedConversationId: conversation.conversationId,
                expectedParticipants: conversation.participants.isEmpty ? nil : conversation.participants
            )
            // 安全拒绝或哈希失配直接透传，绝不掩盖
            if detail.resultVerification == .aclDenied
                || detail.resultVerification == .taskMismatch
                || detail.resultVerification == .hashMismatch {
                return detail
            }
            // 若关联 task.json 已被清理缺失，保留 .missing 与 resultText = nil，同时回填消息本身的脱敏摘要与元信息
            if detail.resultVerification == .missing && detail.executionStatus == "missing" {
                let rawSummary = message.summaryFull.isEmpty ? message.summary : message.summaryFull
                let redactedSummary = TaskSummaryExtractor.redactSensitive(rawSummary.trimmingCharacters(in: .whitespacesAndNewlines))
                return DispatchTaskDetail(
                    taskId: tid,
                    requestToken: requestToken,
                    isConversationMessageOnly: false,
                    mode: message.kind,
                    transport: nil,
                    callerAgent: message.fromAgent,
                    callerSession: message.fromSession,
                    targetAgent: message.toAgent,
                    targetSession: message.toSession,
                    conversationId: conversation.conversationId,
                    messageId: message.messageId,
                    replyToMessageId: message.replyToMessageId,
                    instructionText: redactedSummary,
                    instructionSource: redactedSummary.isEmpty ? "missing" : "summary",
                    executionStatus: message.status,
                    executionEvent: nil,
                    deliveryState: message.deliveryState,
                    wakeChannel: message.wakeChannel.isEmpty ? nil : message.wakeChannel,
                    receiptVerified: message.receiptVerified,
                    receiptDetail: message.receiptDetail.isEmpty ? nil : message.receiptDetail,
                    resultText: nil,
                    resultVerification: .missing,
                    verificationNote: detail.verificationNote,
                    errorReason: nil,
                    createdAt: message.createdAt,
                    updatedAt: message.updatedAt,
                    archivedAt: message.archivedAt ?? conversation.archivedAt,
                    canPreciseJumpToTask: false
                )
            }
            // 补全消息级标识（保留已核验的任务详情全部字段）
            return DispatchTaskDetail(
                taskId: detail.taskId,
                requestToken: detail.requestToken,
                isConversationMessageOnly: false,
                mode: detail.mode,
                transport: detail.transport,
                callerAgent: detail.callerAgent,
                callerSession: detail.callerSession,
                targetAgent: detail.targetAgent,
                targetSession: detail.targetSession,
                conversationId: detail.conversationId ?? conversation.conversationId,
                messageId: detail.messageId ?? message.messageId,
                replyToMessageId: detail.replyToMessageId ?? message.replyToMessageId,
                instructionText: detail.instructionText,
                instructionSource: detail.instructionSource,
                executionStatus: detail.executionStatus,
                executionEvent: detail.executionEvent,
                deliveryState: detail.deliveryState,
                wakeChannel: detail.wakeChannel ?? (message.wakeChannel.isEmpty ? nil : message.wakeChannel),
                receiptVerified: detail.receiptVerified,
                receiptDetail: detail.receiptDetail ?? (message.receiptDetail.isEmpty ? nil : message.receiptDetail),
                resultText: detail.resultText,
                resultVerification: detail.resultVerification,
                verificationNote: detail.verificationNote,
                errorReason: detail.errorReason,
                createdAt: detail.createdAt > 0 ? detail.createdAt : message.createdAt,
                updatedAt: detail.updatedAt > 0 ? detail.updatedAt : message.updatedAt,
                archivedAt: detail.archivedAt,
                canPreciseJumpToTask: false,
                submitObserved: detail.submitObserved,
                autoResendAllowed: detail.autoResendAllowed,
                recoveryState: detail.recoveryState
            )
        }

        // 无关联 taskId 的纯对话消息：基于消息本身构造只读详情
        let rawMsgText = message.summaryFull.isEmpty ? message.summary : message.summaryFull
        let redactedText = TaskSummaryExtractor.redactSensitive(rawMsgText.trimmingCharacters(in: .whitespacesAndNewlines))
        let errStatuses: Set<String> = [
            "error", "route_blocked", "deferred_busy", "deferred_draft",
            "deferred_window_mismatch", "deferred_no_flash",
            "unsubmitted_residue", "write_unverified", "residue_readonly", "submitted_unconfirmed",
            "not_queued", "interrupted", "watch_failed", "launch_failed",
        ]
        let errDelivery: Set<String> = ["deferred", "rejected", "submitted_unconfirmed", "unsubmitted_residue", "error"]
        var msgError: String? = nil
        if errStatuses.contains(message.status) || (!message.receiptVerified && errDelivery.contains(message.deliveryState)) {
            let rawErr = message.receiptDetail.trimmingCharacters(in: .whitespacesAndNewlines)
            let chosen = rawErr.isEmpty ? message.status : rawErr
            msgError = TaskSummaryExtractor.redactSensitive(chosen)
        }

        return DispatchTaskDetail(
            taskId: message.messageId,
            requestToken: requestToken,
            isConversationMessageOnly: true,
            mode: message.kind,
            transport: nil,
            callerAgent: message.fromAgent,
            callerSession: message.fromSession,
            targetAgent: message.toAgent,
            targetSession: message.toSession,
            conversationId: conversation.conversationId,
            messageId: message.messageId,
            replyToMessageId: message.replyToMessageId,
            instructionText: redactedText,
            instructionSource: redactedText.isEmpty ? "missing" : "summary",
            executionStatus: message.status,
            executionEvent: nil,
            deliveryState: message.deliveryState,
            wakeChannel: message.wakeChannel.isEmpty ? nil : message.wakeChannel,
            receiptVerified: message.receiptVerified,
            receiptDetail: message.receiptDetail.isEmpty ? nil : message.receiptDetail,
            resultText: nil,
            resultVerification: .summaryOnly,
            verificationNote: L10n.t("纯对话消息无独立任务结果文件，当前展示脱敏摘要与回执状态", "Conversation message has no standalone task result file; showing redacted summary and receipt status"),
            errorReason: msgError,
            createdAt: message.createdAt,
            updatedAt: message.updatedAt,
            archivedAt: message.archivedAt ?? conversation.archivedAt,
            canPreciseJumpToTask: false
        )
    }
}

// MARK: - 宿主桥接（仅 MCP）统一只读快照、预览与单宿主安全桥接/取消桥接服务

enum HostBridgeState: String, Equatable {
    case connected = "connected"                  // Synapse 托管且未修改的 MCP 已配置
    case connectedExternal = "connected_external" // MCP 已配置但为外部自建/用户已修改/可信历史旧项
    case conflict = "conflict"                    // MCP 配置文件损坏或归属账本损坏
    case disconnected = "disconnected"            // 未配置 Synapse MCP（仅有历史 Skill 仍视为未桥接）

    static func fromWire(_ raw: String?) -> HostBridgeState {
        switch (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines) {
        case "connected":
            return .connected
        case "connected_external", "connectedExternal":
            return .connectedExternal
        case "conflict":
            return .conflict
        default:
            return .disconnected
        }
    }
}

struct HostBridgeItem: Equatable {
    let id: String
    let title: String
    let installed: Bool
    let disabled: Bool
    let mcpConfigured: Bool
    let mcpOwnership: String          // managed_unmodified / modified_by_user / unverified_provenance / corrupted / absent
    let mcpSharedWith: [String]
    let legacyConfirmable: Bool
    let bridgeState: HostBridgeState
    let hasManagedMcp: Bool
    let canCancelManaged: Bool
    let statusDetail: String
    let mcpFile: String
    let ready: Bool
}

struct HostBridgeSnapshot: Equatable {
    let hosts: [HostBridgeItem]       // 仅包含本机已安装且 Synapse 支持的宿主集合
    let totalHostsCount: Int          // 当前本机可用宿主总数（作为分母）
    let installedCount: Int           // == totalHostsCount
    let enabledInstalledCount: Int
    let disabledCount: Int
    let readyCount: Int
    let bridgedHostsCount: Int        // 当前可用集合中实际已配置 MCP 的宿主数（作为分子）
    let conflictCount: Int            // 当前可用集合中配置/账本损坏冲突数
    let ledgerCorrupted: Bool
    let supportedHostsCount: Int      // Synapse 支持宿主目录总数（仅内部参考，不作分母）

    init(
        hosts: [HostBridgeItem],
        totalHostsCount: Int? = nil,
        installedCount: Int? = nil,
        enabledInstalledCount: Int? = nil,
        disabledCount: Int? = nil,
        readyCount: Int? = nil,
        bridgedHostsCount: Int? = nil,
        conflictCount: Int? = nil,
        ledgerCorrupted: Bool = false,
        supportedHostsCount: Int = SynapseConfigStore.agents.count
    ) {
        // 单一真源：始终只保留本机已安装且 Synapse 支持的宿主集合，未安装项绝不展示、不占位、不计入分母与统计
        let filtered = SynapseConfigStore.orderedBridgeHosts(hosts.filter(\.installed))
        self.hosts = filtered
        let availCount = filtered.count
        self.totalHostsCount = totalHostsCount.map { _ in availCount } ?? availCount
        self.installedCount = installedCount.map { _ in availCount } ?? availCount
        self.enabledInstalledCount = enabledInstalledCount.map { _ in filtered.filter { !$0.disabled }.count } ?? filtered.filter { !$0.disabled }.count
        self.disabledCount = disabledCount.map { _ in filtered.filter(\.disabled).count } ?? filtered.filter(\.disabled).count
        self.readyCount = readyCount.map { _ in filtered.filter(\.ready).count } ?? filtered.filter(\.ready).count
        self.bridgedHostsCount = bridgedHostsCount.map { _ in
            filtered.filter { $0.bridgeState == .connected || $0.bridgeState == .connectedExternal }.count
        } ?? filtered.filter { $0.bridgeState == .connected || $0.bridgeState == .connectedExternal }.count
        self.conflictCount = conflictCount.map { _ in
            filtered.filter { $0.bridgeState == .conflict }.count
        } ?? filtered.filter { $0.bridgeState == .conflict }.count
        self.ledgerCorrupted = ledgerCorrupted
        self.supportedHostsCount = supportedHostsCount
    }

    /// 唯一复用的本机已安装且支持宿主有序集合（已按社区热度相对顺序排布）
    var availableHosts: [HostBridgeItem] { hosts }
    var availableCount: Int { hosts.count }
    var availableBridgedCount: Int { bridgedHostsCount }
    var availableConflictCount: Int { conflictCount }
    var availableEnabledCount: Int { enabledInstalledCount }

    func host(id: String) -> HostBridgeItem? {
        let key = id.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return hosts.first { $0.id.lowercased() == key }
    }
}

struct HostBridgeRemovePreview: Equatable {
    let ok: Bool
    let hostId: String
    let title: String
    let mcpAction: String
    let mcpFile: String
    let willRemovePaths: [String]
    let willPreserveItems: [String]
    let refusedReasons: [String]
    let canProceed: Bool
    let reloadRequired: Bool
    let legacyConfirmToken: String?
    let legacyCommandSummary: String?
    let legacyEnvKeys: [String]       // 仅键名，绝不含值
}

struct HostBridgeActionResult: Equatable {
    let ok: Bool
    let action: String                // "apply" | "remove" | "apply_all"
    let hostId: String?               // nil 表示批量
    let reloadRequired: Bool
    let changed: Bool
    let refusedReason: String?
    let messageZh: String
    let messageEn: String
    let refreshedSnapshot: HostBridgeSnapshot?
}

extension SynapseConfigStore {
    /// 社区热度固定顺序（仅用于宿主桥接网格卡片，不影响路由/监控台等其他视图；静态常量，零联网/零遥测）
    static var hostBridgePopularityOrder: [String] {
        ["claude", "codex", "cursor", "agy", "opencode", "windsurf", "gemini", "zcode"]
    }

    /// 按指定顺序（缺省使用 hostBridgePopularityOrder）重排宿主数组，确保入选宿主相对顺序稳定不丢不重
    static func orderedBridgeHosts(_ hosts: [HostBridgeItem], order: [String]? = nil) -> [HostBridgeItem] {
        let effectiveOrder = order ?? hostBridgePopularityOrder
        var byId: [String: HostBridgeItem] = [:]
        var uniqueOrderInInput: [String] = []
        for item in hosts {
            let key = item.id.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if byId[key] == nil {
                byId[key] = item
                uniqueOrderInInput.append(key)
            }
        }
        var result: [HostBridgeItem] = []
        result.reserveCapacity(byId.count)
        var emitted = Set<String>()
        for rawId in effectiveOrder {
            let key = rawId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if !emitted.contains(key), let item = byId[key] {
                result.append(item)
                emitted.insert(key)
            }
        }
        for key in uniqueOrderInInput where !emitted.contains(key) {
            if let item = byId[key] {
                result.append(item)
                emitted.insert(key)
            }
        }
        return result
    }

    private final class BridgePipeDataBox: @unchecked Sendable {
        var data = Data()
    }

    private static func runSynapseCLIDetailed(
        _ arguments: [String]
    ) -> (exitCode: Int32, json: [String: Any]?, errorJson: [String: Any]?, stdout: String, stderr: String) {
        guard let cli = resolveSynapseCLIPath() else {
            return (127, nil, ["error": "cli_not_found"], "", "")
        }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: cli)
        proc.arguments = arguments
        proc.environment = currentEnvMap()
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        do {
            try proc.run()
            let errBox = BridgePipeDataBox()
            let group = DispatchGroup()
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                errBox.data = errPipe.fileHandleForReading.readDataToEndOfFile()
                group.leave()
            }
            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            group.wait()
            proc.waitUntilExit()
            let outText = String(data: outData, encoding: .utf8) ?? ""
            let errText = String(data: errBox.data, encoding: .utf8) ?? ""
            let parsedOut = (try? JSONSerialization.jsonObject(with: outData)) as? [String: Any]
            let parsedErr = (try? JSONSerialization.jsonObject(with: errBox.data)) as? [String: Any]
            return (proc.terminationStatus, parsedOut, parsedErr, outText, errText)
        } catch {
            return (1, nil, ["error": "cli_launch_failed"], "", "")
        }
    }

    private static func bridgeStringArray(_ raw: Any?) -> [String] {
        guard let arr = raw as? [Any] else { return [] }
        return arr.compactMap { $0 as? String }
    }

    private static func isLegacySkillPath(_ path: String) -> Bool {
        let lower = path.lowercased()
        return lower.hasSuffix("/skill.md") || lower.contains("/skills/")
    }

    private static func isLegacySkillReason(_ code: String) -> Bool {
        code.lowercased().contains("skill")
    }

    /// 严格按 MCP 字段解析单个宿主状态，完全忽略任何历史 Skill 字段与旧版 partial 状态，
    /// 确保同时兼容 R16 MCP-only integrate.py 与任何历史快照。
    static func parseBridgeHostItem(_ raw: [String: Any], ledgerCorrupted: Bool = false) -> HostBridgeItem? {
        guard let id = raw["id"] as? String, !id.isEmpty else { return nil }
        let title = (raw["title"] as? String) ?? DispatchTaskSummary.agentDisplayName(id)
        let installed = (raw["installed"] as? Bool) ?? false
        let disabled = (raw["disabled"] as? Bool) ?? false
        let mcpConfigured = (raw["mcpConfigured"] as? Bool) ?? false
        let rawOwnership = (raw["mcpOwnership"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let mcpOwnership: String = {
            if let own = rawOwnership, !own.isEmpty {
                return own
            }
            return mcpConfigured ? "unverified_provenance" : "absent"
        }()
        let mcpSharedWith = bridgeStringArray(raw["mcpSharedWith"])
        let legacyConfirmable = !ledgerCorrupted && ((raw["legacyConfirmable"] as? Bool) ?? false) && mcpSharedWith.isEmpty
        let mcpFile = (raw["mcpFile"] as? String) ?? ""
        let hasManagedMcp = !ledgerCorrupted && (mcpOwnership == "managed_unmodified") && mcpConfigured

        let bridgeState: HostBridgeState
        if !installed {
            bridgeState = .disconnected
        } else if ledgerCorrupted || mcpOwnership == "corrupted" {
            bridgeState = .conflict
        } else if mcpConfigured {
            bridgeState = hasManagedMcp ? .connected : .connectedExternal
        } else {
            bridgeState = .disconnected
        }

        let canCancelManaged: Bool
        if !installed || ledgerCorrupted || mcpOwnership == "corrupted" {
            canCancelManaged = false
        } else {
            canCancelManaged = (hasManagedMcp && mcpSharedWith.isEmpty) || legacyConfirmable
        }

        let statusDetail: String
        if !installed {
            statusDetail = "not_installed"
        } else if ledgerCorrupted {
            statusDetail = "corrupted_ledger"
        } else if mcpOwnership == "corrupted" {
            statusDetail = "corrupted_config"
        } else if disabled {
            statusDetail = "disabled_route"
        } else if bridgeState == .connectedExternal {
            if legacyConfirmable {
                statusDetail = "legacy_confirmable"
            } else if mcpOwnership == "modified_by_user" {
                statusDetail = "modified_by_user"
            } else {
                statusDetail = "external_unmanaged"
            }
        } else if bridgeState == .connected {
            statusDetail = mcpSharedWith.isEmpty ? "ok" : "shared_config"
        } else {
            statusDetail = "disconnected"
        }

        let ready = installed && !disabled && !ledgerCorrupted && mcpConfigured && mcpOwnership != "corrupted"
        return HostBridgeItem(
            id: id,
            title: title,
            installed: installed,
            disabled: disabled,
            mcpConfigured: mcpConfigured,
            mcpOwnership: mcpOwnership,
            mcpSharedWith: mcpSharedWith,
            legacyConfirmable: legacyConfirmable,
            bridgeState: bridgeState,
            hasManagedMcp: hasManagedMcp,
            canCancelManaged: canCancelManaged,
            statusDetail: statusDetail,
            mcpFile: mcpFile,
            ready: ready
        )
    }

    static func parseHostBridgeSnapshot(from json: [String: Any]) -> HostBridgeSnapshot? {
        guard let rawHosts = json["hosts"] as? [[String: Any]] else {
            return nil
        }
        let ledgerCorrupted = (json["ledgerCorrupted"] as? Bool) ?? false
        let installedItems = rawHosts.compactMap { parseBridgeHostItem($0, ledgerCorrupted: ledgerCorrupted) }.filter(\.installed)
        let supportedHostsCount = optionalInt(json["supportedHostsCount"]) ?? agents.count
        return HostBridgeSnapshot(
            hosts: installedItems,
            ledgerCorrupted: ledgerCorrupted,
            supportedHostsCount: supportedHostsCount
        )
    }

    static func parseHostBridgeRemovePreview(from json: [String: Any], requestedHostId: String) -> HostBridgeRemovePreview {
        let ok = (json["ok"] as? Bool) ?? false
        let resolvedId = (json["id"] as? String) ?? requestedHostId
        let title = (json["title"] as? String) ?? DispatchTaskSummary.agentDisplayName(resolvedId)
        let mcpAction = (json["mcpAction"] as? String) ?? "absent"
        let rawPaths = bridgeStringArray(json["willRemovePaths"]).filter { !isLegacySkillPath($0) }
        let rawPreserve = bridgeStringArray(json["willPreserveItems"]).filter { $0.range(of: "skill", options: .caseInsensitive) == nil }
        var refusedReasons = bridgeStringArray(json["refusedReasons"]).filter { !isLegacySkillReason($0) }

        var legacyConfirmToken: String? = nil
        var legacyCommandSummary: String? = nil
        var legacyEnvKeys: [String] = []
        var legacyMcpFile: String = ""
        if let lp = json["legacyPreview"] as? [String: Any] {
            if let tok = lp["confirmToken"] as? String, !tok.isEmpty {
                legacyConfirmToken = tok
            }
            if let f = lp["mcpFile"] as? String, !f.isEmpty {
                legacyMcpFile = f
            }
            if let summary = lp["commandSummary"] as? String, !summary.isEmpty {
                legacyCommandSummary = summary
            } else if let cmd = (lp["command"] as? String) ?? (lp["executable"] as? String), !cmd.isEmpty {
                let args = bridgeStringArray(lp["args"])
                legacyCommandSummary = ([cmd] + args).joined(separator: " ")
            }
            // 仅保留环境变量键名，绝不接受包含 '=' 的值片段
            legacyEnvKeys = bridgeStringArray(lp["envKeys"]).filter { !$0.isEmpty && !$0.contains("=") }
        }

        let mcpFile = (json["mcpFile"] as? String) ?? rawPaths.first ?? legacyMcpFile
        let mcpWillAct = (mcpAction == "will_remove_managed" || (mcpAction == "needs_legacy_confirm" && legacyConfirmToken != nil))
        let blockedByCorruption = refusedReasons.contains("refused_corrupted_ledger")
            || refusedReasons.contains("corrupted_ledger")
            || refusedReasons.contains("refused_corrupted_config")
            || mcpAction == "keep_corrupted"
        let canProceed = ok && mcpWillAct && !blockedByCorruption
        let reloadRequired = canProceed ? ((json["reloadRequired"] as? Bool) ?? true) : false

        if !canProceed && refusedReasons.isEmpty {
            switch mcpAction {
            case "keep_modified_by_user":
                refusedReasons.append("refused_modified_by_user")
            case "keep_unverified":
                refusedReasons.append("refused_unverified_provenance")
            case "keep_shared":
                refusedReasons.append("refused_shared_config_in_use")
            case "keep_corrupted":
                refusedReasons.append("refused_corrupted_config")
            case "not_installed":
                refusedReasons.append("host_not_installed")
            default:
                refusedReasons.append("no_managed_entries")
            }
        }

        return HostBridgeRemovePreview(
            ok: ok,
            hostId: resolvedId,
            title: title,
            mcpAction: mcpAction,
            mcpFile: mcpFile,
            willRemovePaths: canProceed ? rawPaths : [],
            willPreserveItems: rawPreserve,
            refusedReasons: refusedReasons,
            canProceed: canProceed,
            reloadRequired: reloadRequired,
            legacyConfirmToken: canProceed ? legacyConfirmToken : nil,
            legacyCommandSummary: legacyCommandSummary,
            legacyEnvKeys: legacyEnvKeys
        )
    }

    private static func bridgeReasonBilingual(_ code: String, title: String) -> (zh: String, en: String) {
        switch code {
        case "host_not_installed", "not_installed":
            return (
                "\(title) 未安装，未写入配置文件",
                "\(title) is not installed; no config files were created"
            )
        case "agent_disabled_requires_reenable", "agent_disabled":
            return (
                "无法桥接：\(title) 当前在「神经突触与路由」页已禁用，请先启用路由后再桥接",
                "Cannot bridge: \(title) is disabled in Synapse & Routing; re-enable it first"
            )
        case "corrupted_integration_ledger", "refused_corrupted_ledger":
            return (
                "无法操作：Synapse 归属账本 integrations.json 已损坏，已中止且未改动任何宿主配置",
                "Blocked: Synapse ownership ledger integrations.json is corrupted; aborted without modifying host configs"
            )
        case "refused_corrupted_config":
            return (
                "无法操作：\(title) 的 MCP 配置文件语法损坏，已中止且原文件未改动，请先人工修复",
                "Blocked: \(title) MCP config file is corrupted; aborted with file untouched — please repair manually"
            )
        case "refused_custom_entry", "already_present_custom":
            return (
                "已保护保留：\(title) 中已有外部自建或自定义 MCP 条目（未覆盖）",
                "Preserved: \(title) has an external or custom MCP entry (not overwritten)"
            )
        case "refused_modified_by_user":
            return (
                "无法自动撤销：\(title) 中的 agent-synapse MCP 已被手动修改，已保护保留",
                "Cannot auto-disconnect: agent-synapse MCP in \(title) was modified manually and preserved safely"
            )
        case "refused_unverified_provenance":
            return (
                "无法自动撤销：\(title) 中的 MCP 为外部接入（非 Synapse 托管），已保护保留",
                "Cannot auto-disconnect: MCP in \(title) is externally managed (not installed by Synapse) and preserved safely"
            )
        case "refused_shared_config_in_use":
            return (
                "无法安全撤销：\(title) 的 MCP 配置文件正与其他启用中的宿主共享，已保护保留",
                "Cannot safely disconnect: \(title) MCP config is shared with another enabled host and preserved safely"
            )
        case "refused_confirmation_mismatch", "invalid_legacy_confirm_token",
             "legacy_confirm_requires_single_host_mcp_only", "legacy_confirm_requires_single_host":
            return (
                "二次确认令牌无效、已过期或配置已变化，操作已中止且未改动原文件",
                "Confirmation token is invalid, stale, or mismatched; aborted with config untouched"
            )
        case "refused_concurrent_modification":
            return (
                "\(title) 配置文件在写入前发生并发变更，已保护保留最新内容，请重试",
                "\(title) config changed concurrently before write; latest file preserved, please retry"
            )
        case "cli_not_found":
            return (
                "未找到 synapse CLI 可执行文件，无法执行宿主桥接",
                "synapse CLI executable not found; unable to run host bridge operation"
            )
        default:
            if code.hasPrefix("write_failed:") || code.hasPrefix("rolled_back_") {
                return (
                    "\(title) 写入失败并已回滚（\(code)），原配置保持完好，可修复后重试",
                    "\(title) write failed and rolled back (\(code)); original config preserved and retryable"
                )
            }
            return (
                "\(title) 操作未完成（\(code)）",
                "\(title) operation incomplete (\(code))"
            )
        }
    }

    /// 同步读取本机已安装且 Synapse 支持的宿主真实 MCP 桥接状态（调用 `synapse integrate status`，由 UI 在后台线程调用）
    static func loadHostBridgeSnapshot() -> HostBridgeSnapshot? {
        let res = runSynapseCLIDetailed(["integrate", "status"])
        guard res.exitCode == 0, let json = res.json else {
            return nil
        }
        return parseHostBridgeSnapshot(from: json)
    }

    /// 只读预览单宿主取消 MCP 桥接的精确影响（调用 `synapse integrate preview-remove --host <id>`）
    static func previewHostBridgeRemoval(hostId: String) -> HostBridgeRemovePreview? {
        let cleanId = hostId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !cleanId.isEmpty, cleanId != "all" else { return nil }
        let res = runSynapseCLIDetailed(["integrate", "preview-remove", "--host", cleanId])
        guard res.exitCode == 0, let json = res.json else {
            return nil
        }
        return parseHostBridgeRemovePreview(from: json, requestedHostId: cleanId)
    }

    /// 单宿主 MCP 桥接（调用 `synapse integrate apply --host <id> --mcp-only` 后自动回读全量快照，绝不写入任何 Skill）
    static func applyHostBridge(hostId: String) -> HostBridgeActionResult {
        let cleanId = hostId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let fallbackTitle = DispatchTaskSummary.agentDisplayName(cleanId)
        guard !cleanId.isEmpty, cleanId != "all" else {
            let snap = loadHostBridgeSnapshot()
            return HostBridgeActionResult(
                ok: false,
                action: "apply",
                hostId: cleanId.isEmpty ? nil : cleanId,
                reloadRequired: false,
                changed: false,
                refusedReason: "invalid_host",
                messageZh: "无效的宿主标识",
                messageEn: "Invalid host identifier",
                refreshedSnapshot: snap
            )
        }

        let res = runSynapseCLIDetailed(["integrate", "apply", "--host", cleanId, "--mcp-only"])
        let refreshed = loadHostBridgeSnapshot()

        guard let json = res.json else {
            let errCode = (res.errorJson?["error"] as? String) ?? (res.exitCode == 127 ? "cli_not_found" : "cli_failed")
            let msg = bridgeReasonBilingual(errCode, title: fallbackTitle)
            return HostBridgeActionResult(
                ok: false,
                action: "apply",
                hostId: cleanId,
                reloadRequired: false,
                changed: false,
                refusedReason: errCode,
                messageZh: msg.zh,
                messageEn: msg.en,
                refreshedSnapshot: refreshed
            )
        }

        let resultsArr = (json["results"] as? [[String: Any]]) ?? []
        let first = resultsArr.first { ($0["id"] as? String)?.lowercased() == cleanId } ?? resultsArr.first ?? [:]
        let title = (first["title"] as? String) ?? fallbackTitle
        let ledgerError = json["ledgerError"] as? String
        let skipped = first["skipped"] as? String
        let mcpCode = (first["mcp"] as? String) ?? ""
        let topOk = (json["ok"] as? Bool) ?? (res.exitCode == 0)
        let itemOk = (first["ok"] as? Bool) ?? topOk
        let mcpChanged = (mcpCode == "updated" || mcpCode == "installed")
        let changed = mcpChanged
        let reloadRequired = (first["reloadRequired"] as? Bool) ?? mcpChanged

        var refusalCodes: [String] = []
        if let le = ledgerError, !le.isEmpty { refusalCodes.append(le) }
        if let sk = skipped, !sk.isEmpty { refusalCodes.append(sk) }
        if mcpCode.hasPrefix("refused_") || mcpCode == "already_present_custom"
            || mcpCode.hasPrefix("write_failed") || mcpCode.hasPrefix("rolled_back_") {
            refusalCodes.append(mcpCode)
        }
        let primaryRefused = refusalCodes.first

        let succeeded: Bool
        if res.exitCode != 0 || !topOk || !itemOk || ledgerError != nil || skipped != nil {
            succeeded = false
        } else if changed {
            succeeded = true
        } else if primaryRefused != nil {
            succeeded = false
        } else {
            succeeded = true
        }

        let messageZh: String
        let messageEn: String
        if let le = ledgerError, !le.isEmpty {
            let m = bridgeReasonBilingual(le, title: title)
            messageZh = m.zh; messageEn = m.en
        } else if let sk = skipped, !sk.isEmpty {
            let m = bridgeReasonBilingual(sk, title: title)
            messageZh = m.zh; messageEn = m.en
        } else if !succeeded, let ref = primaryRefused {
            let m = bridgeReasonBilingual(ref, title: title)
            messageZh = m.zh; messageEn = m.en
        } else if changed {
            if reloadRequired {
                messageZh = "已为 \(title) 写入 Synapse MCP 配置；已打开的 \(title) 需重载 MCP 或重启宿主后生效"
                messageEn = "Configured Synapse MCP for \(title); reload MCP or restart running \(title) to take effect"
            } else {
                messageZh = "已为 \(title) 写入 Synapse MCP 配置"
                messageEn = "Configured Synapse MCP for \(title)"
            }
        } else {
            messageZh = "\(title) 已配置 Synapse MCP，无需重复写入（如宿主已打开请确认已重载 MCP）"
            messageEn = "Synapse MCP is already configured for \(title); no changes needed (reload running host if needed)"
        }

        return HostBridgeActionResult(
            ok: succeeded,
            action: "apply",
            hostId: cleanId,
            reloadRequired: reloadRequired,
            changed: changed,
            refusedReason: primaryRefused,
            messageZh: messageZh,
            messageEn: messageEn,
            refreshedSnapshot: refreshed
        )
    }

    /// 单宿主取消 MCP 桥接（严格只移除经归属核验或二次确认的 MCP，绝不触碰任何 Skill；操作后自动回读全量快照）
    static func removeHostBridge(hostId: String, confirmLegacyToken: String? = nil) -> HostBridgeActionResult {
        let cleanId = hostId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let fallbackTitle = DispatchTaskSummary.agentDisplayName(cleanId)
        guard !cleanId.isEmpty, cleanId != "all" else {
            let snap = loadHostBridgeSnapshot()
            return HostBridgeActionResult(
                ok: false,
                action: "remove",
                hostId: cleanId.isEmpty ? nil : cleanId,
                reloadRequired: false,
                changed: false,
                refusedReason: "invalid_host",
                messageZh: "无效的宿主标识",
                messageEn: "Invalid host identifier",
                refreshedSnapshot: snap
            )
        }

        var args = ["integrate", "remove", "--host", cleanId]
        if let rawTok = confirmLegacyToken?.trimmingCharacters(in: .whitespacesAndNewlines), !rawTok.isEmpty {
            // 兼容旧版 bridge 作用域令牌（不附 --mcp-only）与 mcp-only 作用域令牌（附 --mcp-only）；
            // 在新版 MCP-only integrate.py 中两者均只移除经确认的历史 MCP，绝不触碰 Skill。
            if !rawTok.hasPrefix("legacy-rm-bridge-") {
                args.append("--mcp-only")
            }
            args.append(contentsOf: ["--confirm-legacy", rawTok])
        } else {
            args.append("--mcp-only")
        }
        let res = runSynapseCLIDetailed(args)
        let refreshed = loadHostBridgeSnapshot()

        guard let json = res.json else {
            let errCode = (res.errorJson?["error"] as? String) ?? (res.exitCode == 127 ? "cli_not_found" : "cli_failed")
            let msg = bridgeReasonBilingual(errCode, title: fallbackTitle)
            return HostBridgeActionResult(
                ok: false,
                action: "remove",
                hostId: cleanId,
                reloadRequired: false,
                changed: false,
                refusedReason: errCode,
                messageZh: msg.zh,
                messageEn: msg.en,
                refreshedSnapshot: refreshed
            )
        }

        let resultsArr = (json["results"] as? [[String: Any]]) ?? []
        let first = resultsArr.first { ($0["id"] as? String)?.lowercased() == cleanId } ?? resultsArr.first ?? [:]
        let title = (first["title"] as? String) ?? fallbackTitle
        let ledgerError = json["ledgerError"] as? String
        let mcpCode = (first["mcp"] as? String) ?? ""
        let topOk = (json["ok"] as? Bool) ?? (res.exitCode == 0)
        let itemOk = (first["ok"] as? Bool) ?? topOk
        let mcpRemoved = (mcpCode == "removed")
        let changed = mcpRemoved
        let reloadRequired = (first["reloadRequired"] as? Bool) ?? mcpRemoved

        var refusalCodes: [String] = []
        if let le = ledgerError, !le.isEmpty { refusalCodes.append(le) }
        if mcpCode.hasPrefix("refused_") || mcpCode.hasPrefix("write_failed") || mcpCode.hasPrefix("rolled_back_") {
            refusalCodes.append(mcpCode)
        }
        let primaryRefused = refusalCodes.first
        let isAbsent = (mcpCode == "absent")

        let succeeded: Bool
        if res.exitCode != 0 || !topOk || !itemOk || ledgerError != nil {
            succeeded = false
        } else if changed || isAbsent {
            succeeded = true
        } else {
            succeeded = false
        }

        let messageZh: String
        let messageEn: String
        if let le = ledgerError, !le.isEmpty {
            let m = bridgeReasonBilingual(le, title: title)
            messageZh = m.zh; messageEn = m.en
        } else if !succeeded, let ref = primaryRefused {
            let m = bridgeReasonBilingual(ref, title: title)
            messageZh = m.zh; messageEn = m.en
        } else if changed {
            if reloadRequired {
                messageZh = "已取消 \(title) 的 Synapse MCP 桥接（自定义配置与会话历史已保留）；已打开的 \(title) 需重载 MCP 或重启宿主后生效"
                messageEn = "Disconnected Synapse MCP for \(title) (your custom configs & history preserved); reload MCP or restart running \(title) to take effect"
            } else {
                messageZh = "已取消 \(title) 的 Synapse MCP 桥接（自定义配置与会话历史已保留）"
                messageEn = "Disconnected Synapse MCP for \(title) (your custom configs & history preserved)"
            }
        } else {
            messageZh = "\(title) 当前未配置 Synapse MCP，未改动任何文件"
            messageEn = "No Synapse MCP entry present for \(title); no files were changed"
        }

        return HostBridgeActionResult(
            ok: succeeded,
            action: "remove",
            hostId: cleanId,
            reloadRequired: reloadRequired,
            changed: changed,
            refusedReason: primaryRefused,
            messageZh: messageZh,
            messageEn: messageEn,
            refreshedSnapshot: refreshed
        )
    }

    /// 批量「一键桥接全部」（调用 `synapse integrate apply --mcp-only` 后自动回读全量快照，绝不写入任何 Skill）
    static func applyAllHostBridges() -> HostBridgeActionResult {
        let res = runSynapseCLIDetailed(["integrate", "apply", "--mcp-only"])
        let refreshed = loadHostBridgeSnapshot()

        guard let json = res.json else {
            let errCode = (res.errorJson?["error"] as? String) ?? (res.exitCode == 127 ? "cli_not_found" : "cli_failed")
            let msg = bridgeReasonBilingual(errCode, title: "Synapse")
            return HostBridgeActionResult(
                ok: false,
                action: "apply_all",
                hostId: nil,
                reloadRequired: false,
                changed: false,
                refusedReason: errCode,
                messageZh: msg.zh,
                messageEn: msg.en,
                refreshedSnapshot: refreshed
            )
        }

        let ledgerError = json["ledgerError"] as? String
        let topOk = (json["ok"] as? Bool) ?? (res.exitCode == 0)
        let resultsArr = (json["results"] as? [[String: Any]]) ?? []
        var updatedCount = 0
        var reloadRequired = false
        var disabledSkipped = 0
        var firstRefused: String? = ledgerError

        for item in resultsArr {
            let mcpCode = (item["mcp"] as? String) ?? ""
            let skipped = item["skipped"] as? String
            if mcpCode == "updated" || mcpCode == "installed" {
                updatedCount += 1
            }
            if (item["reloadRequired"] as? Bool) == true || mcpCode == "updated" || mcpCode == "installed" {
                reloadRequired = true
            }
            if skipped == "agent_disabled" {
                disabledSkipped += 1
            }
            if firstRefused == nil {
                if mcpCode.hasPrefix("refused_") || mcpCode.hasPrefix("write_failed") || mcpCode.hasPrefix("rolled_back_") {
                    firstRefused = mcpCode
                }
            }
        }

        let succeeded = (res.exitCode == 0) && topOk && (ledgerError == nil)
        let changed = updatedCount > 0
        let bridged = refreshed?.availableBridgedCount ?? 0
        let total = refreshed?.availableCount ?? 0

        let messageZh: String
        let messageEn: String
        if let le = ledgerError {
            let m = bridgeReasonBilingual(le, title: "Synapse")
            messageZh = m.zh; messageEn = m.en
        } else if total == 0 {
            messageZh = "未检测到本机已安装且支持的宿主（0/0），未写入任何配置"
            messageEn = "No supported hosts detected on this Mac (0/0); no configs were written"
        } else if !succeeded {
            let reason = firstRefused ?? "apply_partial_error"
            messageZh = "批量桥接未全部成功（\(reason)），当前已接入 \(bridged)/\(total)；请展开查看冲突宿主原因"
            messageEn = "Batch bridge completed with errors (\(reason)), bridged \(bridged)/\(total); expand to inspect conflicting hosts"
        } else if changed {
            let disZh = disabledSkipped > 0 ? "（已跳过 \(disabledSkipped) 个路由已禁用宿主）" : ""
            let disEn = disabledSkipped > 0 ? " (\(disabledSkipped) disabled skipped)" : ""
            let relZh = reloadRequired ? "；已打开宿主需重载 MCP 或重启后生效" : ""
            let relEn = reloadRequired ? "; reload MCP or restart running hosts to take effect" : ""
            messageZh = "已为 \(updatedCount) 家宿主写入 Synapse MCP 配置，当前已接入 \(bridged)/\(total)\(disZh)\(relZh)"
            messageEn = "Configured Synapse MCP for \(updatedCount) host(s), bridged \(bridged)/\(total)\(disEn)\(relEn)"
        } else {
            let disZh = disabledSkipped > 0 ? "（已跳过 \(disabledSkipped) 个路由已禁用宿主）" : ""
            let disEn = disabledSkipped > 0 ? " (\(disabledSkipped) disabled skipped)" : ""
            messageZh = "所有本机已安装且启用的宿主均已配置 Synapse MCP（当前已接入 \(bridged)/\(total)）\(disZh)"
            messageEn = "All locally installed enabled hosts already have Synapse MCP configured (\(bridged)/\(total))\(disEn)"
        }

        return HostBridgeActionResult(
            ok: succeeded,
            action: "apply_all",
            hostId: nil,
            reloadRequired: reloadRequired,
            changed: changed,
            refusedReason: firstRefused,
            messageZh: messageZh,
            messageEn: messageEn,
            refreshedSnapshot: refreshed
        )
    }
}
