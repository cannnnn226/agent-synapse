import Foundation

// MARK: - 中英文双语系统（支持 auto 跟随系统 / zh 简体中文 / en English，实时无重启切换）

enum AppLang: String, CaseIterable {
    case zh
    case en

    static func resolve(setting: String) -> AppLang {
        switch setting.lowercased() {
        case "zh", "zh-cn", "zh-hans": return .zh
        case "en", "en-us": return .en
        default:
            // 动态读取 macOS 全局 AppleLanguages，确保系统语言在线切换时无需重启也能实时跟随
            if let globalLangs = UserDefaults.standard.persistentDomain(forName: UserDefaults.globalDomain)?["AppleLanguages"] as? [String],
               let first = globalLangs.first?.lowercased() {
                return first.hasPrefix("zh") ? .zh : .en
            }
            let preferred = Locale.preferredLanguages.first?.lowercased() ?? "zh"
            return preferred.hasPrefix("zh") ? .zh : .en
        }
    }
}

enum L10n {
    static var current: AppLang {
        SynapseConfigStore.resolvedLanguage()
    }

    static func t(_ zh: String, _ en: String, lang: AppLang? = nil) -> String {
        (lang ?? current) == .zh ? zh : en
    }

    static func modeLabel(_ mode: String, lang: AppLang? = nil) -> String {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app": return t("原窗口 App", "Visible App", lang: lang)
        case "tui": return t("终端 TUI", "Terminal TUI", lang: lang)
        case "cli": return t("原生 CLI", "Native CLI", lang: lang)
        case "acp": return t("ACP 协议", "ACP Protocol", lang: lang)
        case "notify": return t("仅通知", "Notify Only", lang: lang)
        default: return mode
        }
    }

    static func modeShort(_ mode: String, lang: AppLang? = nil) -> String {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app": return t("App", "App", lang: lang)
        case "tui": return "TUI"
        case "cli": return "CLI"
        case "acp": return "ACP"
        case "notify": return t("通知", "Notify", lang: lang)
        default: return mode
        }
    }

    static func statusLabel(_ status: String, lang: AppLang? = nil) -> String {
        switch status {
        case "prepared": return t("已登记", "Prepared", lang: lang)
        case "starting": return t("启动中", "Starting", lang: lang)
        case "watching": return t("监听中", "Watching", lang: lang)
        case "working": return t("工作中", "Working", lang: lang)
        case "sending": return t("回传中", "Delivering", lang: lang)
        case "done": return t("已完成", "Completed", lang: lang)
        case "error": return t("执行失败", "Failed", lang: lang)
        case "woken", "queued": return t("已唤醒", "Woken", lang: lang)
        case "notified": return t("已通知", "Notified", lang: lang)
        case "deferred_busy": return t("用户忙碌·待重试", "User Busy · Retry", lang: lang)
        case "deferred_draft": return t("保留草稿·待重试", "Draft Kept · Retry", lang: lang)
        case "deferred_window_mismatch": return t("窗口未匹配·待重试", "Window Mismatch · Retry", lang: lang)
        case "barrier_waiting": return t("等待并行汇聚", "Barrier Waiting", lang: lang)
        case "interrupted": return t("被打断", "Interrupted", lang: lang)
        case "cancelled": return t("已取消", "Cancelled", lang: lang)
        case "not_queued": return t("未入队", "Not Queued", lang: lang)
        case "watch_failed": return t("监听失败", "Watch Failed", lang: lang)
        case "launch_failed": return t("启动失败", "Launch Failed", lang: lang)
        default: return status
        }
    }

    static func relativeTime(_ updatedAt: Int, lang: AppLang? = nil) -> String {
        guard updatedAt > 0 else { return "" }
        let delta = max(0, Int(Date().timeIntervalSince1970) - updatedAt)
        if delta < 60 { return t("\(delta)秒前", "\(delta)s ago", lang: lang) }
        if delta < 3600 { return t("\(delta / 60)分钟前", "\(delta / 60)m ago", lang: lang) }
        if delta < 86400 { return t("\(delta / 3600)小时前", "\(delta / 3600)h ago", lang: lang) }
        return t("\(delta / 86400)天前", "\(delta / 86400)d ago", lang: lang)
    }
}
