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
    /// 离线渲染与布局自测用的纯内存语言覆盖（绝不改写磁盘 config.json）
    static var overrideLang: AppLang? = nil

    static var current: AppLang {
        overrideLang ?? SynapseConfigStore.resolvedLanguage()
    }

    static func t(_ zh: String, _ en: String, lang: AppLang? = nil) -> String {
        (lang ?? current) == .zh ? zh : en
    }

    static func groupItemsCount(_ count: Int, active: Int = 0, lang: AppLang? = nil) -> String {
        let unit = count == 1 ? "item" : "items"
        if active > 0 {
            return t("运行中 \(active) · \(count) 条", "\(active) active · \(count) \(unit)", lang: lang)
        }
        return t("\(count) 条", "\(count) \(unit)", lang: lang)
    }

    static func modeLabel(_ mode: String, lang: AppLang? = nil) -> String {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app": return t("原窗口 App", "Visible App", lang: lang)
        case "tui": return t("终端 TUI", "Terminal TUI", lang: lang)
        case "cli": return t("原生 CLI", "Native CLI", lang: lang)
        case "acp": return t("ACP 协议", "ACP Protocol", lang: lang)
        case "notify": return t("仅提醒我", "Alert Me", lang: lang)
        default: return mode
        }
    }

    static func modeShort(_ mode: String, lang: AppLang? = nil) -> String {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app": return t("App", "App", lang: lang)
        case "tui": return "TUI"
        case "cli": return "CLI"
        case "acp": return "ACP"
        case "notify": return t("提醒", "Alert", lang: lang)
        default: return mode
        }
    }

    enum DeliveryFailureClass: String, Equatable {
        /// 写后未提交且可能残留输入框残文（严禁标为「待重试」，仅只读核查）
        case unsubmittedResidueReadonly
        /// 已发提交或传输回执不确定（严禁标为「待重试」，仅只读复核）
        case submittedUnconfirmedReadonly
        /// 写前安全退避但不可自动重试（0 写入、0 残文，严禁标为「待重试」）
        case prewriteDeferredManual
        /// 写前安全退避且可安全重试（0 写入、0 残文）
        case prewriteDeferredRetryable
        /// 非退避/正常状态
        case other
    }

    static func isUnsubmittedResidueDetail(_ detail: String?) -> Bool {
        guard let raw = detail?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return false
        }
        return raw == "chunk_overwrite_detected"
            || raw == "text_truncated_or_mismatch"
            || raw == "cleanup_aborted_content_changed"
            || raw.hasPrefix("write_unverified_")
    }

    static func isPostSubmitUnconfirmedDetail(_ detail: String?) -> Bool {
        guard let raw = detail?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return false
        }
        return raw == "submit_unconfirmed"
            || raw.hasPrefix("submit_unconfirmed_")
            || raw == "receipt_timeout_unconfirmed"
            || raw == "bg_send_uncertain"
            || raw == "bg_send_invalid_receipt"
            || raw == "rpc_response_lost"
            || raw == "rpc_write_partial"
            || raw == "send_interrupted_unconfirmed"
    }

    static func classifyDeliveryFailure(
        status: String,
        deliveryState: String?,
        receiptDetail: String?,
        submitObserved: Bool?,
        autoResendAllowed: Bool?,
        recoveryState: String?
    ) -> DeliveryFailureClass {
        let st = status.trimmingCharacters(in: .whitespacesAndNewlines)
        let ds = (deliveryState ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let rs = (recoveryState ?? "").trimmingCharacters(in: .whitespacesAndNewlines)

        // 1. 显式未提交残文态，或写中/写后未提交错误码（如 chunk_overwrite_detected / write_unverified_* / text_truncated_or_mismatch）
        if st == "unsubmitted_residue" || st == "write_unverified" || st == "residue_readonly"
            || ds == "unsubmitted_residue"
            || rs == "unsubmitted_residue_readonly"
            || (submitObserved != true && isUnsubmittedResidueDetail(receiptDetail)) {
            return .unsubmittedResidueReadonly
        }

        // 2. 已跨提交边界或回执不确定（严禁标为待重试）
        if st == "submitted_unconfirmed"
            || ds == "submitted_unconfirmed"
            || rs == "unconfirmed_readonly"
            || submitObserved == true && st != "done" && st != "woken" && st != "queued"
            || isPostSubmitUnconfirmedDetail(receiptDetail) {
            return .submittedUnconfirmedReadonly
        }

        // 3. 写前退避类状态：按是否允许自动重试明确区分「写前安全退避·不重试」与「写前退避·待重试」
        let deferredStatuses: Set<String> = [
            "deferred_busy", "deferred_draft", "deferred_window_mismatch", "deferred_no_flash", "not_queued",
        ]
        if deferredStatuses.contains(st) {
            if autoResendAllowed == false || rs == "deferred_manual" {
                return .prewriteDeferredManual
            }
            return .prewriteDeferredRetryable
        }

        return .other
    }

    static func taskStatusLabel(
        status: String,
        deliveryState: String?,
        receiptVerified: Bool?,
        receiptDetail: String?,
        submitObserved: Bool?,
        autoResendAllowed: Bool?,
        recoveryState: String?,
        isProcessPaused: Bool = false,
        isProcessExited: Bool = false,
        lang: AppLang? = nil
    ) -> String {
        if isProcessPaused {
            return t("已暂停", "Paused", lang: lang)
        }
        if isProcessExited {
            return t("已停止", "Stopped", lang: lang)
        }
        if status == "route_blocked" {
            return t("路由已阻断", "Route Blocked", lang: lang)
        }
        if deliveryState == "delivered_verified" && receiptVerified == true {
            return t("已实收", "Verified", lang: lang)
        }
        if deliveryState == "returned_inline" {
            return t("已原请求返回", "Returned Inline", lang: lang)
        }
        if deliveryState == "inline_ready" {
            return t("待原请求取回", "Ready · Pending Read", lang: lang)
        }
        if (status == "woken" || status == "queued") && receiptVerified == false {
            return status == "queued"
                ? t("已入队·待实收", "Queued · Unverified", lang: lang)
                : t("已发送·待确认", "Sent · Unconfirmed", lang: lang)
        }
        switch classifyDeliveryFailure(
            status: status,
            deliveryState: deliveryState,
            receiptDetail: receiptDetail,
            submitObserved: submitObserved,
            autoResendAllowed: autoResendAllowed,
            recoveryState: recoveryState
        ) {
        case .unsubmittedResidueReadonly:
            return t("未提交·有残文·仅核查", "Unsubmitted · Residue · Inspect", lang: lang)
        case .submittedUnconfirmedReadonly:
            return t("提交未知·仅核查", "Unconfirmed · Inspect Only", lang: lang)
        case .prewriteDeferredManual:
            return t("写前退避·不重试", "Pre-Write Deferred · Manual", lang: lang)
        case .prewriteDeferredRetryable, .other:
            return statusLabel(status, lang: lang)
        }
    }

    static func statusLabel(_ status: String, lang: AppLang? = nil) -> String {
        switch status {
        case "prepared": return t("已登记", "Prepared", lang: lang)
        case "waiting_target": return t("等待目标会话", "Waiting for Target", lang: lang)
        case "starting": return t("启动中", "Starting", lang: lang)
        case "watching": return t("监听中", "Watching", lang: lang)
        case "working": return t("工作中", "Working", lang: lang)
        case "sending": return t("回传中", "Delivering", lang: lang)
        case "done": return t("已完成", "Completed", lang: lang)
        case "error": return t("执行失败", "Failed", lang: lang)
        case "woken": return t("已唤醒", "Woken", lang: lang)
        case "queued": return t("已入队", "Queued", lang: lang)
        case "notified": return t("仅系统通知", "Notified Only", lang: lang)
        case "deferred_busy": return t("用户忙碌·待重试", "User Busy · Retry", lang: lang)
        case "deferred_draft": return t("保留草稿·待重试", "Draft Kept · Retry", lang: lang)
        case "deferred_window_mismatch": return t("窗口未匹配·待重试", "Window Mismatch · Retry", lang: lang)
        case "deferred_no_flash": return t("已禁切窗·待重试", "No-Flash · Retry", lang: lang)
        case "unsubmitted_residue", "write_unverified", "residue_readonly":
            return t("未提交·有残文·仅核查", "Unsubmitted · Residue · Inspect", lang: lang)
        case "submitted_unconfirmed":
            return t("提交未知·仅核查", "Unconfirmed · Inspect Only", lang: lang)
        case "unknown", "unconfirmed": return t("待确认", "Unconfirmed", lang: lang)
        case "barrier_waiting": return t("等待并行汇聚", "Barrier Waiting", lang: lang)
        case "interrupted": return t("被打断", "Interrupted", lang: lang)
        case "cancelled": return t("已取消", "Cancelled", lang: lang)
        case "not_queued": return t("未入队", "Not Queued", lang: lang)
        case "watch_failed": return t("监听失败", "Watch Failed", lang: lang)
        case "launch_failed": return t("启动失败", "Launch Failed", lang: lang)
        case "route_blocked": return t("路由已阻断", "Route Blocked", lang: lang)
        case "paused": return t("已暂停", "Paused", lang: lang)
        default: return status
        }
    }

    static func recoveryStateLabel(_ state: String, lang: AppLang? = nil) -> String {
        switch state {
        case "recovered_watching": return t("已自动恢复监听", "Watch Resumed", lang: lang)
        case "waiting_target": return t("等待目标就绪", "Waiting for Target", lang: lang)
        case "waiting_session_match": return t("等待目标会话切回", "Waiting for Session Match", lang: lang)
        case "wait_timeout": return t("等待超时·未投递", "Wait Timed Out · Undelivered", lang: lang)
        case "wait_aborted": return t("等待已中止", "Wait Aborted", lang: lang)
        case "unsubmitted_residue_readonly": return t("未提交有残文·仅只读核查", "Unsubmitted Residue · Read-Only Inspect", lang: lang)
        case "unconfirmed_readonly": return t("提交未知·仅只读复核", "Unconfirmed · Read-Only Recheck", lang: lang)
        case "error_superseded_recoverable": return t("原错误已被后续恢复", "Transient Error Superseded", lang: lang)
        case "needs_watch_recovery": return t("待恢复监听", "Needs Watch Recovery", lang: lang)
        case "pending_delivery": return t("待安全补发通知", "Pending Safe Delivery", lang: lang)
        case "pending_finalize": return t("待收口兄弟任务", "Pending Group Finalize", lang: lang)
        case "awaiting_receipt": return t("已入队·待实收", "Queued · Awaiting Receipt", lang: lang)
        case "recheck_ready": return t("可只读确认实收", "Receipt Ready to Verify", lang: lang)
        case "manual_required": return t("需人工核查", "Manual Check Required", lang: lang)
        case "deferred_retryable": return t("退避·可手动重试", "Deferred · Retryable", lang: lang)
        case "deferred_manual": return t("已安全退避", "Safely Deferred", lang: lang)
        case "launch_retry_pending": return t("待重试拉起监听", "Watch Launch Retry Pending", lang: lang)
        case "recovered_settled": return t("恢复后已收口", "Recovered & Settled", lang: lang)
        case "inline_ready": return t("已就绪·待原请求取回", "Ready · Pending Read", lang: lang)
        case "healthy_active": return t("监听正常", "Active", lang: lang)
        case "not_recoverable": return t("未确认·不自动恢复", "Unconfirmed · Not Auto-Recovered", lang: lang)
        case "terminal_interrupted": return t("已打断·不恢复", "Interrupted · Terminal", lang: lang)
        case "terminal_cancelled": return t("已取消·不恢复", "Cancelled · Terminal", lang: lang)
        case "archived": return t("已归档", "Archived", lang: lang)
        default: return state
        }
    }

    static func recoveryReasonLabel(_ reason: String, lang: AppLang? = nil) -> String {
        switch reason {
        case "watcher_not_running": return t("原监听进程已退出", "Watcher process exited", lang: lang)
        case "watcher_resumed": return t("已按原锚点继续监听", "Resumed from persisted anchor", lang: lang)
        case "offline_terminal_detected": return t("目标离线期间已终结", "Target finished while offline", lang: lang)
        case "target_transcript_missing", "target_rollout_missing", "target_jsonl_missing", "zcode_db_missing", "zcode_db_busy", "target_not_ready":
            return t("目标会话存储暂未就绪", "Target session storage not ready yet", lang: lang)
        case "result_persisted_unsent", "protocol_result_persisted_unsent":
            return t("结果已落盘但尚未发出通知", "Result persisted before wake was sent", lang: lang)
        case "group_completed_unsent": return t("任务组已全员终结但尚未发汇总", "Group finished before summary was sent", lang: lang)
        case "group_already_settled": return t("任务组已汇总，待收口成员态", "Group already settled", lang: lang)
        case "send_interrupted_unconfirmed": return t("发送中断且状态未知，禁止盲发", "Send interrupted; blind resend blocked", lang: lang)
        case "protocol_worker_lost": return t("协议执行进程失联，禁止重放 prompt", "Protocol worker lost; prompt replay blocked", lang: lang)
        case "queued_awaiting_session_consumption": return t("已入队，等待目标会话消费", "Queued, waiting for session consumption", lang: lang)
        case "delivery_unconfirmed": return t("尚未确认目标会话收件", "Receipt not yet confirmed", lang: lang)
        case "late_receipt_detected", "queued_receipt_detected": return t("已检测到迟到实收，待只读收敛", "Late receipt detected; ready to verify", lang: lang)
        case "late_duplicate_detected", "duplicate_receipt_detected", "ambiguous_concurrent_or_serial_receipt":
            return t("检测到重复或歧义实收，已阻断自动重发", "Duplicate or ambiguous receipt detected", lang: lang)
        case "preflight_shared_editor_non_atomic_submit":
            return t("共享输入框无法原子提交，已写前退避", "Shared editor non-atomic submit deferred", lang: lang)
        case "daemon_unavailable": return t("守护/队列服务暂未就绪", "Daemon unavailable", lang: lang)
        case "notification_failed": return t("系统通知投递失败", "System notification failed", lang: lang)
        case "watch_failed": return t("上次监听异常退出", "Previous watcher failed", lang: lang)
        case "launch_failed": return t("上次拉起监听服务失败", "Previous watcher launch failed", lang: lang)
        case "unconfirmed_task", "unconfirmed_or_unbound": return t("任务尚未确认或缺少原绑定", "Task unconfirmed or missing binding", lang: lang)
        case "user_interrupted": return t("已被用户新消息打断", "Interrupted by new user message", lang: lang)
        case "task_cancelled": return t("任务已取消", "Task cancelled", lang: lang)
        case "inline_ready_pending_owner_read": return t("目标已完成，等待原发起会话校验取回", "Target done; waiting for verified caller read", lang: lang)
        case "inline_waiting_caller": return t("等待原发起会话在请求中取回", "Waiting for caller request to read inline", lang: lang)
        case "preflight_session_not_matched", "target_session_not_active":
            return t("目标窗口当前显示其他会话，等待自然切回", "Window shows another session; waiting for target", lang: lang)
        case "preflight_draft_not_empty", "preflight_draft_present":
            return t("目标输入框有未发送草稿，等待清空", "Target composer has draft; waiting", lang: lang)
        case "preflight_draft_has_attachments", "preflight_attachments_present":
            return t("目标输入框有待发附件，等待清空", "Target composer has attachments; waiting", lang: lang)
        case "deferred_busy":
            return t("目标会话正忙，等待空闲后单次投递", "Target busy; waiting to deliver once", lang: lang)
        case "chunk_overwrite_detected":
            return t("分块回读检测到覆盖或异常，已中止且未提交（严禁盲删重发）", "Chunk readback detected overwrite/mismatch; aborted unsubmitted (no blind delete/resend)", lang: lang)
        case "text_truncated_or_mismatch":
            return t("写后全文核验长度或内容不一致，已中止且未提交（严禁盲删重发）", "Post-write full-text mismatch/truncation; aborted unsubmitted (no blind delete/resend)", lang: lang)
        case "cleanup_aborted_content_changed":
            return t("清理前检测到输入框内容变化，已中止清理以保留用户文本", "Composer changed before cleanup; cleanup aborted to preserve user text", lang: lang)
        case "write_unverified_user_input_detected":
            return t("写入期间检测到目标窗口用户键鼠活动，已中止且未提交", "Target-window user input detected mid-write; aborted unsubmitted", lang: lang)
        case "write_unverified_session_changed":
            return t("写入期间目标窗口或会话发生切换，已中止且未提交", "Target window/session changed mid-write; aborted unsubmitted", lang: lang)
        case "write_unverified_attachments_changed":
            return t("写入期间检测到附件变化，已中止且未提交", "Composer attachments changed mid-write; aborted unsubmitted", lang: lang)
        case "write_unverified_focus_changed":
            return t("写入期间输入框焦点变化，已中止且未提交", "Composer focus changed mid-write; aborted unsubmitted", lang: lang)
        case "write_unverified_unreadable":
            return t("写入后无法读取输入框正文，已中止且未提交", "Composer text unreadable after write; aborted unsubmitted", lang: lang)
        case "write_unverified_state_lost":
            return t("写入后输入框正文意外消失，已中止且未提交", "Composer text disappeared after write; aborted unsubmitted", lang: lang)
        case "write_unverified_empty":
            return t("写入后输入框仍为空，已中止且未提交", "Composer remained empty after write; aborted unsubmitted", lang: lang)
        case "write_unverified_partial", "write_unverified_ax_error", "write_unverified_submit_key", "write_unverified_cleanup":
            return t("写入过程未完整核验，可能残留未提交文本（禁止自动重发）", "Write not fully verified; possible unsubmitted residue (auto-resend blocked)", lang: lang)
        case "bg_send_uncertain", "bg_send_invalid_receipt", "rpc_response_lost", "rpc_write_partial":
            return t("后台投递回执不完整，仅只读复核且禁止重发", "Background delivery receipt uncertain; read-only recheck only", lang: lang)
        case "receipt_timeout_unconfirmed", "submit_unconfirmed":
            return t("已尝试提交但尚未核验目标实收，仅只读复核且禁止重发", "Submit attempted but receipt unconfirmed; read-only recheck only", lang: lang)
        case "preflight_cold_start_focus_risk_no_flash":
            return t("严格禁切窗下冷启动存在夺焦风险，已在写前安全退避", "Cold-start focus risk under no-flash; deferred before write", lang: lang)
        case "preflight_windowless_reopen_focus_risk_no_flash":
            return t("严格禁切窗下无窗重建存在夺焦风险，已在写前安全退避", "Windowless reopen focus risk under no-flash; deferred before write", lang: lang)
        default:
            if reason.hasPrefix("submit_unconfirmed_") {
                return t("已发提交但尚未核验目标实收，仅只读复核且禁止重发", "Submit dispatched but receipt unconfirmed; read-only recheck only", lang: lang)
            }
            if reason.hasPrefix("write_unverified_") {
                return t("写入未完整核验，可能存在未提交残文（仅只读核查）", "Write unverified; possible unsubmitted residue (read-only inspect)", lang: lang)
            }
            return reason
        }
    }

    static func recoveryActionLabel(_ action: String, lang: AppLang? = nil) -> String {
        switch action {
        case "auto_resume_watch": return t("重启/后台扫描将自动恢复监听", "Auto-resumes watching on restart", lang: lang)
        case "wait_target_ready": return t("等待目标就绪后自动继续", "Waits for target then resumes automatically", lang: lang)
        case "auto_recover_delivery", "auto_recover_group_wake", "auto_retry_pre_send":
            return t("重启/后台扫描将安全补发一次", "Auto-delivers once safely on recovery", lang: lang)
        case "auto_finalize_sibling": return t("重启/后台扫描将自动收口", "Auto-finalizes sibling on recovery", lang: lang)
        case "inspect_composer_residue_readonly":
            return t("请人工只读核查目标输入框残文，切勿盲删或自动重发", "Inspect target composer residue manually; never blind-delete or auto-resend", lang: lang)
        case "recheck_receipt": return t("可运行 wake-retry 只读复核实收", "Run wake-retry to verify receipt read-only", lang: lang)
        case "verify_caller_session_or_recheck":
            return t("请核对发起会话或运行 wake-retry 只读复核", "Check caller session or run wake-retry (read-only)", lang: lang)
        case "inspect_and_redispatch_manually":
            return t("请核实目标状态后按需手动重派", "Inspect target state and redispatch manually if needed", lang: lang)
        case "wake_retry": return t("解除退避原因后运行 wake-retry", "Clear deferral condition then run wake-retry", lang: lang)
        case "read_result": return t("可运行 synapse result 提取结果", "Run synapse result to inspect output", lang: lang)
        case "retry_launch": return t("下次后台检查将重试拉起监听", "Retries watcher launch on next recovery tick", lang: lang)
        default: return ""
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

    private static let tsFormatterLock = NSLock()
    private static let tsFormatter: DateFormatter = {
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.dateFormat = "yyyy-MM-dd HH:mm:ss"
        return df
    }()

    static func formattedTimestamp(_ ts: Int, lang: AppLang? = nil) -> String {
        guard ts > 0 else { return "—" }
        let date = Date(timeIntervalSince1970: TimeInterval(ts))
        tsFormatterLock.lock()
        let absText = tsFormatter.string(from: date)
        tsFormatterLock.unlock()
        let rel = relativeTime(ts, lang: lang)
        return rel.isEmpty ? absText : "\(absText) (\(rel))"
    }

    static func groupHeaderSummary(
        total: Int,
        active: Int,
        attention: Int,
        isConversation: Bool,
        matched: Int? = nil,
        lang: AppLang? = nil
    ) -> String {
        var parts: [String] = []
        if active > 0 {
            parts.append(t("运行中 \(active)", "\(active) active", lang: lang))
        }
        if attention > 0 {
            parts.append(t("需关注 \(attention)", "\(attention) attention", lang: lang))
        }
        let unitZh = isConversation ? "条消息" : "条任务"
        let unitEn: String = {
            if isConversation { return total == 1 ? "message" : "messages" }
            return total == 1 ? "task" : "tasks"
        }()
        if let m = matched, m != total {
            parts.append(t("命中 \(m) / 共 \(total) \(unitZh)", "\(m) matched / \(total) \(unitEn)", lang: lang))
        } else {
            parts.append(t("\(total) \(unitZh)", "\(total) \(unitEn)", lang: lang))
        }
        return parts.joined(separator: " · ")
    }

    static func monitorSummary(
        groups: Int,
        items: Int,
        active: Int,
        attention: Int,
        isConversation: Bool,
        isArchived: Bool,
        matchedGroups: Int? = nil,
        matchedItems: Int? = nil,
        searchQuery: String = "",
        filterActive: Bool = false,
        lang: AppLang? = nil
    ) -> String {
        let groupUnitZh = isConversation ? "个对话" : "个会话"
        let itemUnitZh = isConversation ? "条消息" : "条任务"
        let groupUnitEn: String = {
            if isConversation { return groups == 1 ? "conversation" : "conversations" }
            return groups == 1 ? "session" : "sessions"
        }()
        let itemUnitEn: String = {
            if isConversation { return items == 1 ? "message" : "messages" }
            return items == 1 ? "task" : "tasks"
        }()

        var parts: [String] = []
        if isArchived {
            parts.append(t("已归档", "Archived", lang: lang))
        } else {
            if active > 0 {
                parts.append(t("运行中 \(active)", "\(active) active", lang: lang))
            }
            if attention > 0 {
                parts.append(t("需关注 \(attention)", "\(attention) attention", lang: lang))
            }
        }
        parts.append(t("\(groups) \(groupUnitZh)", "\(groups) \(groupUnitEn)", lang: lang))
        parts.append(t("\(items) \(itemUnitZh)", "\(items) \(itemUnitEn)", lang: lang))

        let trimmedQuery = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        if filterActive || !trimmedQuery.isEmpty {
            let mg = matchedGroups ?? 0
            let mi = matchedItems ?? 0
            if mi == 0 {
                if !trimmedQuery.isEmpty {
                    parts.append(t("未命中「\(trimmedQuery)」", "No match for “\(trimmedQuery)”", lang: lang))
                } else {
                    parts.append(t("筛选无命中", "No filter match", lang: lang))
                }
            } else {
                parts.append(t("命中 \(mg) \(groupUnitZh) / \(mi) 条", "Matched \(mg) / \(mi)", lang: lang))
            }
        }
        return parts.joined(separator: " · ")
    }

    static func statusFilterLabel(_ filter: TaskStatusFilter, count: Int = 0, lang: AppLang? = nil) -> String {
        switch filter {
        case .all:
            return t("全部", "All", lang: lang)
        case .active:
            return count > 0
                ? t("进行中 \(count)", "Active \(count)", lang: lang)
                : t("进行中", "Active", lang: lang)
        case .attention:
            return count > 0
                ? t("需关注 \(count)", "Attention \(count)", lang: lang)
                : t("需关注", "Attention", lang: lang)
        }
    }

    static func deliveryStateLabel(
        _ state: String,
        receiptVerified: Bool,
        receiptDetail: String? = nil,
        submitObserved: Bool? = nil,
        lang: AppLang? = nil
    ) -> String {
        if receiptVerified || state == "delivered_verified" {
            return t("已实收核验", "Delivered & Verified", lang: lang)
        }
        if state == "unsubmitted_residue"
            || (submitObserved != true && isUnsubmittedResidueDetail(receiptDetail)) {
            return t("未提交·有残文（仅只读核查）", "Unsubmitted · Residue (Read-Only Inspect)", lang: lang)
        }
        switch state {
        case "returned_inline": return t("已原请求返回", "Returned Inline", lang: lang)
        case "inline_ready": return t("已就绪·待原请求取回", "Ready · Pending Inline Read", lang: lang)
        case "queued": return t("已入队·待实收", "Queued · Awaiting Receipt", lang: lang)
        case "sent", "woken": return t("已发送·待核验", "Sent · Unverified", lang: lang)
        case "submitted_unconfirmed": return t("提交未知·仅只读复核", "Unconfirmed · Read-Only Recheck", lang: lang)
        case "deferred": return t("已安全退避", "Safely Deferred", lang: lang)
        case "notified": return t("仅系统通知", "Notified Only", lang: lang)
        case "failed": return t("投递失败", "Delivery Failed", lang: lang)
        case "pending": return t("等待投递", "Pending Delivery", lang: lang)
        default: return statusLabel(state, lang: lang)
        }
    }

    static func instructionSourceLabel(_ source: String, lang: AppLang? = nil) -> String {
        switch source {
        case "prompt": return t("指令内容（脱敏实录）", "Instruction (Sanitized Prompt)", lang: lang)
        case "summary": return t("工作摘要（仅安全摘要）", "Summary (Safe Summary Only)", lang: lang)
        default: return t("指令内容（缺失或不可读）", "Instruction (Missing / Unavailable)", lang: lang)
        }
    }

    static func verificationStatusLabel(_ status: TaskDetailVerificationStatus, lang: AppLang? = nil) -> String {
        switch status {
        case .verified:
            return t("已核验结果 ✓", "Verified Result ✓", lang: lang)
        case .summaryOnly:
            return t("无独立结果文件（仅摘要）", "Summary Only (No Result File)", lang: lang)
        case .hashMismatch:
            return t("⚠ 哈希校验不匹配（已拒绝展示未核验正文）", "⚠ Hash Mismatch (Unverified Content Hidden)", lang: lang)
        case .missing:
            return t("结果文件缺失", "Result File Missing", lang: lang)
        case .aclDenied:
            return t("⚠ 权限与归属校验未通过（已拒绝展示）", "⚠ Ownership / ACL Denied (Hidden)", lang: lang)
        case .taskMismatch:
            return t("⚠ 任务 ID 校验不匹配（已拦截防串单）", "⚠ Task ID Mismatch (Blocked)", lang: lang)
        case .unavailable:
            return t("结果暂不可核验", "Result Unavailable / Unverifiable", lang: lang)
        }
    }

    static func hostBridgeStateLabel(item: HostBridgeItem, lang: AppLang? = nil) -> String {
        switch item.bridgeState {
        case .connected, .connectedExternal:
            if !item.mcpSharedWith.isEmpty {
                return t("共享 MCP 配置", "Shared MCP config", lang: lang)
            }
            if item.canCancelManaged {
                return t("MCP 已配置", "MCP configured", lang: lang)
            }
            if item.mcpOwnership == "modified_by_user" {
                return t("MCP 配置已修改", "MCP config modified", lang: lang)
            }
            return t("外部 MCP 配置", "External MCP config", lang: lang)
        case .conflict:
            if item.statusDetail == "corrupted_ledger" {
                return t("安装记录损坏", "Damaged install record", lang: lang)
            }
            if item.statusDetail == "corrupted_config" || item.mcpOwnership == "corrupted" {
                return t("MCP 配置损坏", "Damaged MCP config", lang: lang)
            }
            return t("MCP 配置冲突", "MCP config conflict", lang: lang)
        case .disconnected:
            return t("未接入", "Not bridged", lang: lang)
        }
    }

    static func hostBridgeSummaryLine(snapshot: HostBridgeSnapshot, lang: AppLang? = nil) -> String {
        let total = snapshot.availableCount
        if total == 0 {
            var emptyParts: [String] = [
                t("未检测到本机支持的宿主（0/0）", "No supported hosts detected (0/0)", lang: lang),
                t("仅 MCP 桥接", "MCP only", lang: lang),
            ]
            if snapshot.ledgerCorrupted {
                emptyParts.append(t("安装记录异常", "install record error", lang: lang))
            }
            return emptyParts.joined(separator: " · ")
        }
        var parts: [String] = [
            t(
                "已接入 \(snapshot.availableBridgedCount)/\(total)",
                "Bridged \(snapshot.availableBridgedCount)/\(total)",
                lang: lang
            )
        ]
        let conflictCount = snapshot.availableConflictCount
        if conflictCount > 0 {
            parts.append(t("冲突 \(conflictCount)", "\(conflictCount) \(conflictCount == 1 ? "conflict" : "conflicts")", lang: lang))
        }
        if snapshot.ledgerCorrupted {
            parts.append(t("安装记录异常", "install record error", lang: lang))
        }
        parts.append(t("改动后请重载 MCP", "Reload MCP to apply", lang: lang))
        return parts.joined(separator: " · ")
    }

    static func hostBridgeEmptyStateMessage(lang: AppLang? = nil) -> String {
        t(
            "未检测到本机已安装且支持的 Agent 宿主（仅按应用或 CLI 真实安装检测，不读取未安装残留配置）。安装任意支持的宿主后点击「刷新检测」即可为其桥接 Synapse MCP。",
            "No locally installed supported Agent hosts detected (detected strictly via installed app or CLI; residual configs are ignored). Install a supported host and click Refresh to bridge Synapse MCP.",
            lang: lang
        )
    }

    static func hostBridgePreviewActionLabel(_ action: String, lang: AppLang? = nil) -> String {
        switch action {
        case "will_remove_managed":
            return t("将移除 Synapse 托管的 agent-synapse MCP 条目", "Will remove Synapse-managed agent-synapse MCP entry", lang: lang)
        case "needs_legacy_confirm":
            return t("确认后移除旧版 agent-synapse MCP 配置", "Remove the older agent-synapse MCP entry after confirmation", lang: lang)
        case "keep_modified_by_user":
            return t("该 MCP 条目已被用户手动修改，无法自动撤销（将完整保留）", "Modified manually; cannot auto-disconnect (preserved)", lang: lang)
        case "keep_unverified":
            return t("外部自建或非 Synapse 托管的 MCP，无法自动撤销（将完整保留）", "External / unmanaged MCP; cannot auto-disconnect (preserved)", lang: lang)
        case "keep_shared":
            return t("与其他启用中的宿主共享同一 MCP 配置文件，无法安全撤销（将完整保留）", "Shared with another enabled host; cannot safely disconnect (preserved)", lang: lang)
        case "keep_corrupted":
            return t("配置文件损坏，为防误写已中止（原文件完整保留）", "Config file corrupted; aborted safely (file untouched)", lang: lang)
        case "absent":
            return t("未配置 Synapse MCP（无需改动）", "Synapse MCP not configured (no change)", lang: lang)
        default:
            return action
        }
    }

    static func hostBridgeLocalizePreserveItem(_ raw: String, lang: AppLang? = nil) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        // 严格过滤任何历史 Skill 保留文案，确保仅 MCP 界面不出现旧 Skill 术语
        if trimmed.range(of: "skill", options: .caseInsensitive) != nil {
            return nil
        }
        switch trimmed {
        case "用户自定义 MCP", "User custom MCP entries", "用户自定义配置与外部 MCP":
            return t("用户自定义配置与外部 MCP 项", "User custom configs & external MCP entries", lang: lang)
        case "其他宿主配置", "Other host configs":
            return t("其他宿主配置", "Other host configs", lang: lang)
        case "路由设置", "Routing settings":
            return t("路由设置", "Routing settings", lang: lang)
        case "登录态与会话历史", "Login state & session history":
            return t("登录态与会话历史", "Login state & session history", lang: lang)
        case "用户修改的 agent-synapse MCP 条目", "User-modified agent-synapse MCP entry":
            return t("用户修改的 agent-synapse MCP 条目", "User-modified agent-synapse MCP entry", lang: lang)
        case "来源不明/自定义 agent-synapse MCP 条目", "Unverified/custom agent-synapse MCP entry":
            return t("外部自建/自定义 MCP 条目", "External/custom MCP entry", lang: lang)
        default:
            if trimmed.hasPrefix("共享 MCP 配置（"), trimmed.hasSuffix("）") {
                let inner = String(trimmed.dropFirst("共享 MCP 配置（".count).dropLast())
                return t("共享 MCP 配置（\(inner)）", "Shared MCP config (\(inner))", lang: lang)
            }
            return trimmed
        }
    }

    static func hostBridgeRefusedReasonLabel(_ reason: String, lang: AppLang? = nil) -> String {
        switch reason {
        case "refused_modified_by_user", "keep_modified_by_user", "modified_by_user":
            return t("该宿主的 Synapse MCP 已被手动修改，无法自动撤销，已保护保留", "Synapse MCP was manually modified; cannot auto-disconnect (preserved)", lang: lang)
        case "refused_unverified_provenance", "keep_unverified", "external_unmanaged", "refused_custom_entry", "already_present_custom":
            return t("该宿主的 MCP 为外部接入（非 Synapse 托管），已保护保留不自动删除", "External MCP (not managed by Synapse); preserved and not auto-removed", lang: lang)
        case "refused_shared_config_in_use", "keep_shared", "shared_config":
            return t("该宿主的 MCP 配置文件正与其他启用中的宿主共享，无法安全单独撤销", "MCP config is shared with another enabled host; cannot safely disconnect", lang: lang)
        case "refused_corrupted", "refused_corrupted_config", "corrupted_config", "keep_corrupted":
            return t("目标 MCP 配置文件损坏，请先人工检查修复（原文件未改动）", "Target MCP config file is corrupted; inspect and repair manually first", lang: lang)
        case "corrupted_ledger", "corrupted_integration_ledger", "refused_corrupted_ledger":
            return t("Synapse 归属账本文件损坏，为防误删已阻止自动改动", "Synapse ownership ledger is corrupted; automatic edits blocked for safety", lang: lang)
        case "agent_disabled_requires_reenable", "agent_disabled", "disabled_route":
            return t("该宿主路由已禁用，请先在「神经突触与路由」页启用", "Routing disabled; re-enable in Synapse & Routing first", lang: lang)
        case "host_not_installed", "not_installed":
            return t("本机未检测到该宿主安装", "Host is not installed on this Mac", lang: lang)
        case "no_managed_entries", "nothing_to_remove", "absent":
            return t("当前没有可安全撤销的 Synapse 托管 MCP 条目", "No removable Synapse-managed MCP entry present", lang: lang)
        default:
            return reason
        }
    }
}
