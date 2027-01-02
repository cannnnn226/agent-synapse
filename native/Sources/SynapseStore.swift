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
