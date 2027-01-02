import AppKit
import ApplicationServices
import CoreGraphics
import CryptoKit
import Foundation
import SQLite3
import UserNotifications

// MARK: - 原生 macOS 侧边栏主控制台（支持自由拉伸、原生全屏、Auto Layout 响应式布局、语言下拉选择、神经突触双向联动）

enum ConsoleTab: Int, CaseIterable {
    case routing = 0
    case tasks = 1
    case permissions = 2
}

private final class FlippedView: NSView {
    override var isFlipped: Bool { true }
}

/// 每行按钮绑定渲染时的异常，列表刷新后绝不按行号改到另一条。
private final class MonitorReadButton: NSButton {
    var alerts: Set<MonitorAlert> = []
    var markRead = true
}

private final class ClickableCardView: NSView {
    var onClick: (() -> Void)?
    var normalBackground: CGColor = NSColor.clear.cgColor { didSet { updateVisualState() } }
    var hoverBackground: CGColor = NSColor.white.withAlphaComponent(0.055).cgColor { didSet { updateVisualState() } }
    var focusBorderColor: CGColor = NSColor(calibratedRed: 0.30, green: 0.82, blue: 0.98, alpha: 0.65).cgColor
    var normalBorderColor: CGColor = NSColor.clear.cgColor { didSet { updateVisualState() } }
    var normalBorderWidth: CGFloat = 0 { didSet { updateVisualState() } }
    private var trackingArea: NSTrackingArea?
    private var isHovered = false
    private var isKeyboardFocused = false

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = 8
        setAccessibilityElement(true)
        setAccessibilityRole(.button)
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override var acceptsFirstResponder: Bool { true }
    override var canBecomeKeyView: Bool { true }

    func triggerClick() {
        onClick?()
    }

    override func accessibilityPerformPress() -> Bool {
        onClick?()
        return true
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let old = trackingArea { removeTrackingArea(old) }
        let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect], owner: self, userInfo: nil)
        addTrackingArea(area)
        trackingArea = area
    }

    override func mouseEntered(with event: NSEvent) {
        isHovered = true
        NSCursor.pointingHand.set()
        updateVisualState()
    }

    override func mouseExited(with event: NSEvent) {
        isHovered = false
        NSCursor.arrow.set()
        updateVisualState()
    }

    override func becomeFirstResponder() -> Bool {
        let ok = super.becomeFirstResponder()
        if ok {
            isKeyboardFocused = true
            updateVisualState()
        }
        return ok
    }

    override func resignFirstResponder() -> Bool {
        let ok = super.resignFirstResponder()
        if ok {
            isKeyboardFocused = false
            updateVisualState()
        }
        return ok
    }

    override func keyDown(with event: NSEvent) {
        if event.keyCode == 49 || event.keyCode == 36 || event.keyCode == 76 {
            onClick?()
            return
        }
        super.keyDown(with: event)
    }

    override func mouseDown(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        for sub in subviews where sub is NSControl {
            // 静态只读 NSTextField（标题、摘要、折叠箭头）属于 NSControl，但点击它们应视为点击整行而非子按钮
            if let tf = sub as? NSTextField, !tf.isEditable, !tf.isSelectable {
                continue
            }
            if sub.frame.insetBy(dx: -2, dy: -2).contains(pt) {
                return
            }
        }
        window?.makeFirstResponder(self)
        onClick?()
    }

    private func updateVisualState() {
        layer?.backgroundColor = isHovered ? hoverBackground : normalBackground
        if isKeyboardFocused {
            layer?.borderColor = focusBorderColor
            layer?.borderWidth = max(1.0, normalBorderWidth)
        } else {
            layer?.borderColor = normalBorderColor
            layer?.borderWidth = normalBorderWidth
        }
    }
}

/// 只读可选可滚动文本框：用于原位展开的任务指令与核验结果正文，支持长文完整阅读、拖拽选择与窄宽度自动换行，且零 Auto Layout 冲突
private final class ReadOnlyTextBoxView: NSView {
    private let scrollView = NSScrollView()
    private let textView = NSTextView()
    private let fixedHeight: CGFloat

    var stringValue: String { textView.string }

    init(
        text: String,
        approxWidth: CGFloat = 340,
        font: NSFont = .systemFont(ofSize: 11.4),
        textColor: NSColor = NSColor.white.withAlphaComponent(0.90),
        minHeight: CGFloat = 36,
        maxHeight: CGFloat = 170
    ) {
        let usableW = max(180, approxWidth - 20)
        let rect = (text as NSString).boundingRect(
            with: NSSize(width: usableW, height: .greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: font]
        )
        self.fixedHeight = min(maxHeight, max(minHeight, ceil(rect.height) + 18))
        super.init(frame: .zero)
        translatesAutoresizingMaskIntoConstraints = false
        wantsLayer = true
        layer?.cornerRadius = 7
        layer?.backgroundColor = NSColor.black.withAlphaComponent(0.26).cgColor
        layer?.borderColor = NSColor.white.withAlphaComponent(0.08).cgColor
        layer?.borderWidth = 0.7

        scrollView.translatesAutoresizingMaskIntoConstraints = false
        scrollView.hasVerticalScroller = true
        scrollView.hasHorizontalScroller = false
        scrollView.autohidesScrollers = true
        scrollView.drawsBackground = false
        scrollView.borderType = .noBorder

        textView.isEditable = false
        textView.isSelectable = true
        textView.isRichText = false
        textView.drawsBackground = false
        textView.font = font
        textView.textColor = textColor
        textView.textContainerInset = NSSize(width: 6, height: 6)
        textView.isHorizontallyResizable = false
        textView.isVerticallyResizable = true
        textView.autoresizingMask = [.width]
        textView.minSize = NSSize(width: 0, height: minHeight)
        textView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        textView.textContainer?.widthTracksTextView = true
        textView.textContainer?.lineFragmentPadding = 2
        textView.textContainer?.containerSize = NSSize(width: usableW, height: CGFloat.greatestFiniteMagnitude)
        textView.string = text

        scrollView.documentView = textView
        addSubview(scrollView)

        NSLayoutConstraint.activate([
            heightAnchor.constraint(equalToConstant: fixedHeight),
            scrollView.topAnchor.constraint(equalTo: topAnchor, constant: 2),
            scrollView.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -2),
            scrollView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 2),
            scrollView.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -2),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func layout() {
        super.layout()
        let contentW = max(140, scrollView.contentSize.width)
        if abs((textView.textContainer?.containerSize.width ?? 0) - contentW) > 1 {
            textView.textContainer?.containerSize = NSSize(width: contentW, height: CGFloat.greatestFiniteMagnitude)
        }
        if let lm = textView.layoutManager, let tc = textView.textContainer {
            lm.ensureLayout(for: tc)
            let used = lm.usedRect(for: tc)
            let contentH = max(scrollView.contentSize.height, ceil(used.height) + 14)
            textView.frame = NSRect(x: 0, y: 0, width: contentW, height: contentH)
        }
    }
}

/// 多轮对话组头图标徽标（与 AgentBadgeView 等尺寸对齐）
private final class ConversationBadgeView: NSView {
    var accent: NSColor = NSColor(calibratedRed: 0.30, green: 0.82, blue: 0.98, alpha: 1) { didSet { needsDisplay = true } }
    private let iconView = NSImageView()

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        translatesAutoresizingMaskIntoConstraints = false
        wantsLayer = true
        layer?.cornerRadius = 6
        iconView.translatesAutoresizingMaskIntoConstraints = false
        iconView.imageScaling = .scaleProportionallyDown
        if let img = NSImage(systemSymbolName: "bubble.left.and.bubble.right.fill", accessibilityDescription: nil) {
            img.isTemplate = true
            iconView.image = img
        }
        addSubview(iconView)
        NSLayoutConstraint.activate([
            iconView.centerXAnchor.constraint(equalTo: centerXAnchor),
            iconView.centerYAnchor.constraint(equalTo: centerYAnchor),
            iconView.widthAnchor.constraint(equalToConstant: 14),
            iconView.heightAnchor.constraint(equalToConstant: 14),
        ])
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func draw(_ dirtyRect: NSRect) {
        layer?.backgroundColor = accent.withAlphaComponent(0.15).cgColor
        layer?.borderColor = accent.withAlphaComponent(0.38).cgColor
        layer?.borderWidth = 0.8
        iconView.contentTintColor = accent
    }
}

/// 原生标题栏交互视图：支持按住拖拽移动窗口 + 双击标题栏立即铺满全屏（再次双击还原）
private final class WindowHeaderDragView: NSView {
    override func mouseDown(with event: NSEvent) {
        if event.clickCount == 2 {
            window?.performZoom(nil)
            return
        }
        window?.performDrag(with: event)
    }
}

/// 精准居中绘制的 Agent 徽标视图（优先展示真实本机 App 图标，缺失时精准居中绘制圆环字母，彻底避免顶部偏移）
private final class AgentBadgeView: NSView {
    var appIcon: NSImage? { didSet { needsDisplay = true } }
    var glyph: String = "A" { didSet { needsDisplay = true } }
    var accent: NSColor = NSColor(calibratedRed: 0.22, green: 0.89, blue: 0.62, alpha: 1) { didSet { needsDisplay = true } }

    override func draw(_ dirtyRect: NSRect) {
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        if let appIcon {
            appIcon.draw(in: bounds, from: .zero, operation: .sourceOver, fraction: 1.0)
            return
        }
        let inset = bounds.insetBy(dx: 1.5, dy: 1.5)
        ctx.setFillColor(accent.withAlphaComponent(0.16).cgColor)
        ctx.fillEllipse(in: inset)
        ctx.setStrokeColor(accent.withAlphaComponent(0.88).cgColor)
        ctx.setLineWidth(1.3)
        ctx.strokeEllipse(in: inset)

        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: glyph.count > 1 ? 11.5 : 13.5, weight: .bold),
            .foregroundColor: accent,
        ]
        let sz = glyph.size(withAttributes: attrs)
        glyph.draw(at: CGPoint(x: bounds.midX - sz.width / 2, y: bounds.midY - sz.height / 2), withAttributes: attrs)
    }
}

/// 原生风格侧边栏导航项（SF Symbols 图标 + 文本 + 仅在需要处理时显示警示标，无多余红/绿未读圆点）
private final class SidebarNavButton: NSView {
    let tab: ConsoleTab
    var onSelect: ((ConsoleTab) -> Void)?

    private let iconView = NSImageView()
    private let titleLabel = NSTextField(labelWithString: "")
    private let warningIcon = NSImageView()
    private var titleTrailingToEdge: NSLayoutConstraint!
    private var titleTrailingToWarning: NSLayoutConstraint!
    private var trackingArea: NSTrackingArea?
    private var isHovered = false
    var isSelected = false { didSet { updateStyle() } }

    init(tab: ConsoleTab, symbolName: String) {
        self.tab = tab
        super.init(frame: .zero)
        translatesAutoresizingMaskIntoConstraints = false
        wantsLayer = true
        layer?.cornerRadius = 8

        iconView.translatesAutoresizingMaskIntoConstraints = false
        iconView.imageScaling = .scaleProportionallyDown
        if let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: nil) {
            img.isTemplate = true
            iconView.image = img
        }
        iconView.contentTintColor = NSColor.white.withAlphaComponent(0.75)

        titleLabel.translatesAutoresizingMaskIntoConstraints = false
        titleLabel.font = .systemFont(ofSize: 13, weight: .medium)
        titleLabel.textColor = NSColor.white.withAlphaComponent(0.85)
        titleLabel.lineBreakMode = .byTruncatingTail

        warningIcon.translatesAutoresizingMaskIntoConstraints = false
        warningIcon.imageScaling = .scaleProportionallyDown
        if let warn = NSImage(systemSymbolName: "exclamationmark.triangle.fill", accessibilityDescription: nil) {
            warn.isTemplate = true
            warningIcon.image = warn
        }
        warningIcon.contentTintColor = NSColor(calibratedRed: 0.98, green: 0.72, blue: 0.24, alpha: 1)
        warningIcon.isHidden = true

        addSubview(iconView)
        addSubview(titleLabel)
        addSubview(warningIcon)

        titleTrailingToEdge = titleLabel.trailingAnchor.constraint(lessThanOrEqualTo: trailingAnchor, constant: -10)
        titleTrailingToWarning = titleLabel.trailingAnchor.constraint(lessThanOrEqualTo: warningIcon.leadingAnchor, constant: -6)
        titleTrailingToWarning.isActive = false

        NSLayoutConstraint.activate([
            heightAnchor.constraint(equalToConstant: 34),
            iconView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            iconView.centerYAnchor.constraint(equalTo: centerYAnchor),
            iconView.widthAnchor.constraint(equalToConstant: 17),
            iconView.heightAnchor.constraint(equalToConstant: 17),

            titleLabel.leadingAnchor.constraint(equalTo: iconView.trailingAnchor, constant: 9),
            titleLabel.centerYAnchor.constraint(equalTo: centerYAnchor),
            titleTrailingToEdge,

            warningIcon.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            warningIcon.centerYAnchor.constraint(equalTo: centerYAnchor),
            warningIcon.widthAnchor.constraint(equalToConstant: 13),
            warningIcon.heightAnchor.constraint(equalToConstant: 13),
        ])
        updateStyle()
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    func setTitle(_ text: String) {
        titleLabel.stringValue = text
    }

    func setNeedsAttention(_ needed: Bool) {
        warningIcon.isHidden = !needed
        titleTrailingToEdge.isActive = !needed
        titleTrailingToWarning.isActive = needed
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let old = trackingArea { removeTrackingArea(old) }
        let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect], owner: self, userInfo: nil)
        addTrackingArea(area)
        trackingArea = area
    }

    override func mouseEntered(with event: NSEvent) {
        isHovered = true
        NSCursor.pointingHand.set()
        updateStyle()
    }

    override func mouseExited(with event: NSEvent) {
        isHovered = false
        NSCursor.arrow.set()
        updateStyle()
    }

    override func mouseDown(with event: NSEvent) {
        onSelect?(tab)
    }

    private func updateStyle() {
        let accent = NSColor(calibratedRed: 0.22, green: 0.89, blue: 0.62, alpha: 1)
        if isSelected {
            layer?.backgroundColor = accent.withAlphaComponent(0.16).cgColor
            layer?.borderColor = accent.withAlphaComponent(0.32).cgColor
            layer?.borderWidth = 0.8
            iconView.contentTintColor = accent
            titleLabel.textColor = .white
            titleLabel.font = .systemFont(ofSize: 13, weight: .semibold)
        } else if isHovered {
            layer?.backgroundColor = NSColor.white.withAlphaComponent(0.065).cgColor
            layer?.borderWidth = 0
            iconView.contentTintColor = NSColor.white.withAlphaComponent(0.92)
            titleLabel.textColor = NSColor.white.withAlphaComponent(0.95)
            titleLabel.font = .systemFont(ofSize: 13, weight: .medium)
        } else {
            layer?.backgroundColor = NSColor.clear.cgColor
            layer?.borderWidth = 0
            iconView.contentTintColor = NSColor.white.withAlphaComponent(0.68)
            titleLabel.textColor = NSColor.white.withAlphaComponent(0.80)
            titleLabel.font = .systemFont(ofSize: 13, weight: .medium)
        }
    }
}

enum DisableSaveDecision {
    case disableAndRemoveMCP
    case disableRoutingOnly
    case cancel
}

enum EnableSaveDecision {
    case enableAndApplyMCP
    case enableRoutingOnly
    case cancel
}

/// 账本出现之前的单一可信历史 `agent-synapse` MCP 接入预览模型（绝不包含或展示任何环境变量值）
struct LegacyMCPRemovalPreview {
    let host: String
    let title: String
    let mcpFile: String
    let commandSummary: String
    let envKeys: [String]
    let confirmToken: String

    init?(dict: [String: Any]) {
        guard let host = dict["host"] as? String, !host.isEmpty,
              let title = dict["title"] as? String, !title.isEmpty,
              let mcpFile = dict["mcpFile"] as? String, !mcpFile.isEmpty,
              let commandSummary = dict["commandSummary"] as? String, !commandSummary.isEmpty,
              let confirmToken = dict["confirmToken"] as? String,
              confirmToken.hasPrefix("legacy-rm-"), confirmToken.count > 16 else {
            return nil
        }
        self.host = host
        self.title = title
        self.mcpFile = mcpFile
        self.commandSummary = commandSummary
        self.envKeys = (dict["envKeys"] as? [String]) ?? []
        self.confirmToken = confirmToken
    }

    var formattedPreviewBody: String {
        let shortFile = LocalEnvironmentDetector.shortenHomePath(mcpFile)
        let envKeyNote: String
        if envKeys.isEmpty {
            envKeyNote = ""
        } else {
            let keysJoined = envKeys.joined(separator: ", ")
            envKeyNote = L10n.t("（仅含环境变量键名 \(keysJoined)，不读取或展示变量值）", " (env keys only: \(keysJoined); values hidden)")
        }
        return L10n.t(
            "该条目早于归属账本创建，但经校验符合 Synapse 单一可信旧安装格式（不会自动收编或自动删除）：\n• 宿主：\(title) (\(host))\n• 配置文件：\(shortFile)\n• 命令：\(commandSummary)\(envKeyNote)\n• 影响：仅移除该历史 agent-synapse MCP 条目；保留用户自定义配置、注释、其他 MCP、登录态、会话历史与路由设置不变。\n• 需重载：移除后，已打开的 \(title) 会话需重载 MCP 或重启宿主才生效。",
            "This entry predates the provenance ledger and matches the single trusted Synapse legacy install format (never auto-adopted or auto-deleted):\n• Host: \(title) (\(host))\n• Config File: \(shortFile)\n• Command: \(commandSummary)\(envKeyNote)\n• Impact: Removes only this legacy agent-synapse MCP entry; keeps your custom configs, comments, other MCPs, login state, session history, and routing settings intact.\n• Reload Required: Running \(title) sessions must reload MCP or restart to take effect."
        )
    }

    func buildAlert() -> NSAlert {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = L10n.t(
            "二次确认：移除 \(title) 中的历史 agent-synapse MCP？",
            "Second Confirmation: Remove legacy agent-synapse MCP from \(title)?"
        )
        alert.informativeText = formattedPreviewBody
        // 默认按钮必须是「取消」（绑定回车与 Esc），防止误触回车删除历史配置
        let cancelBtn = alert.addButton(withTitle: L10n.t("取消（保留配置）", "Cancel (Keep Config)"))
        cancelBtn.keyEquivalent = "\r"
        let confirmBtn = alert.addButton(withTitle: L10n.t("确认仅移除该历史 MCP", "Confirm Remove Legacy MCP"))
        confirmBtn.keyEquivalent = ""
        if #available(macOS 11.0, *) {
            confirmBtn.hasDestructiveAction = true
        }
        return alert
    }
}

final class MainConsoleWindowController: NSObject, NSWindowDelegate {
    private var window: NSWindow?
    private var navButtons: [ConsoleTab: SidebarNavButton] = [:]
    private var sidebarSectionLabel: NSTextField?
    private var sidebarSubtitleLabel: NSTextField?
    private var languageCaptionLabel: NSTextField?
    private var languagePopup: NSPopUpButton?

    private var pageTitleLabel: NSTextField?
    private var statusPill: NSTextField?
    private var pinButton: NSButton?
    private var tabViews: [NSView] = []
    private var currentTab: ConsoleTab = .routing
    private var hasSelectedInitialTab = false
    private var selectedAgentId: String = "agy"
    private var isPinnedOnTop = false
    private var lastAppliedLang: AppLang?
    private var lastAppliedLangSetting: String?
    private var localeObserver: NSObjectProtocol?

    // Tab 1: 神经突触画布 + 单选中节点精简配置卡（点哪个节点配哪个，极简不堆表单）
    private var synapseCanvas: SynapseCanvasView?
    private var inspectorCard: NSView?
    private var inspectorBadge: AgentBadgeView?
    private var inspectorTitleLabel: NSTextField?
    private var inspectorSubLabel: NSTextField?
    private var inspectorModeCaption: NSTextField?
    private var inspectorModeControl: NSSegmentedControl?
    private var currentInspectorModes: [String] = []
    private var inspectorAppRow: NSView?
    private var inspectorAppCaption: NSTextField?
    private var inspectorAppPopup: NSPopUpButton?
    private var inspectorAppPopupKey: String = ""
    private var inspectorACPField: NSTextField?
    private var inspectorInfoLabel: NSTextField?
    private var configSavedHint: NSTextField?

    private var presetCaptionLabel: NSTextField?
    private var presetControl: NSSegmentedControl?
    private var minIdleTitleLabel: NSTextField?
    private var minIdleValueLabel: NSTextField?
    private var minIdleStepper: NSStepper?
    private var liveIdleLabel: NSTextField?
    private var copyMCPButton: NSButton?
    private var openCfgButton: NSButton?
    private var saveBarHintLabel: NSTextField?
    private var revertConfigButton: NSButton?
    private var saveConfigButton: NSButton?

    // 路由配置草稿态：切换任何选项仅修改内存草稿并实时预览，点击「保存配置」才写入 config.json
    private var draftModes: [String: String] = [:]
    private var draftApps: [String: String] = [:]
    private var draftTerminals: [String: String] = [:]
    private var draftACPCommands: [String: String] = [:]
    private var draftDisabledAgents: Set<String> = []
    private var draftMinIdle: Double = 2.0
    private var draftIdleTimeout: Double = 12.0
    private var hasLoadedDraft = false
    private var isDraftDirty = false
    private var lastTransientHint: String?
    private var lastTransientIsWarning = false
    private var disableAgentButton: NSButton?
    private var sidecarButton: NSButton?
    private var pendingDelivery: DeliveryAction?
    private var removeMCPButton: NSButton?
    private var disabledStripContainer: NSView?
    private var disabledStripStack: NSStackView?
    private var disabledStripHeightConstraint: NSLayoutConstraint?
    private var disabledStripTopConstraint: NSLayoutConstraint?

    /// 可注入的保存确认决策器（生产态为 nil 时弹原生 NSAlert 供用户明确选择；无界面自测时注入决策闭包零弹窗验证全部路径）
    var disableSaveDecisionProvider: (([AgentMeta]) -> DisableSaveDecision)?
    var enableSaveDecisionProvider: (([AgentMeta]) -> EnableSaveDecision)?
    var removeOnlyConfirmProvider: ((AgentMeta) -> Bool)?
    var legacyRemovalSecondConfirmProvider: ((LegacyMCPRemovalPreview) -> Bool)?

    // Tab 2: 任务监控台（未归档/已归档双视图 + 3 种规范分组 + 轻量状态筛选 + 默认最近 3 条与历史展开 + 原位只读详情）
    private var taskScopeControl: NSSegmentedControl?
    private var showArchivedTasks = false { didSet { lastReadBatch = [] } }
    private var taskStatusFilter: TaskStatusFilter = .all { didSet { lastReadBatch = [] } }
    private var taskStatusFilterControl: NSSegmentedControl?
    private var taskSummaryLabel: NSTextField?
    private var taskGroupCaption: NSTextField?
    private var taskGroupPopup: NSPopUpButton?
    private var taskSearchField: NSSearchField?
    /// 任务搜索关键词（「未归档」「已归档」两个页签共用，切页签后继续生效）
    private var taskSearchQuery: String = "" { didSet { if oldValue != taskSearchQuery { lastReadBatch = [] } } }
    private var monitorRead = MonitorReadState.load()
    private var markAllReadButton: MonitorReadButton?
    private var lastReadBatch: Set<MonitorAlert> = []
    private var taskClearButton: NSButton?
    private var openDirButton: NSButton?
    private var taskRefreshButton: NSButton?
    private var taskScrollView: NSScrollView?
    private var taskStackView: NSStackView?
    private var recentTasksCache: [DispatchTaskSummary] = []
    private var recentConversationsCache: [ConversationRecord] = []
    private var conversationParticipantTitlesCache: [String: String] = [:]
    private var displayedTasksCache: [DispatchTaskSummary] = []
    private var lastRenderedTasksFingerprint: String = ""
    private var refreshGeneration: UInt64 = 0
    private let refreshQueue = DispatchQueue(label: "local.agent-synapse.console-refresh", qos: .userInitiated)
    private var isRefreshingTasks = false
    /// 用户手动展开(true)/收起(false)的会话/对话组，持久化到 UserDefaults；活跃与归档视图各自记忆。
    /// 没有记录的组走默认：仅「未归档」视图的第一个组展开，「已归档」视图全部收起。
    private static let groupExpandDefaultsKey = "taskGroupExpandState"
    private static let defaultVisibleItemsPerGroup = 3
    private static let historyExpandStep = 25
    private var groupExpandState: [String: Bool] = (UserDefaults.standard.dictionary(forKey: MainConsoleWindowController.groupExpandDefaultsKey) as? [String: Bool]) ?? [:]
    private var disableExpandPersistence = false
    private var renderForceExpandGroups = false
    private var renderForceExpandHistory = false
    /// 仅用于离线渲染与纯内存布局自测的分组模式覆盖（绝不改写 config.json）
    private var renderGroupModeOverride: String? = nil
    /// 每组历史展开条数上限（按归档范围 + 分组模式 + 规范 groupKey 记忆，刷新保留）
    private var groupHistoryVisibleLimit: [String: Int] = [:]
    /// 搜索命中子集时，用户显式点击「显示本组其余 N 条」的组集合（搜索词变化时自动清空）
    private var searchExpandedAllInGroup: Set<String> = []
    /// 当前原位展开的只读详情键（默认同时仅打开一条："task:<taskId>" 或 "conv:<convId>:msg:<msgId>"）
    private var expandedDetailKey: String? = nil
    /// 递增的按需只读详情加载令牌，防止快速切换或迟到回调串单覆盖当前条目
    private var currentDetailLoadToken: UInt64 = 0
    private var loadedDetailByKey: [String: DispatchTaskDetail] = [:]
    private let detailLoadQueue = DispatchQueue(label: "local.agent-synapse.task-detail-readonly", qos: .userInitiated)

    private struct GroupArchiveActionInfo {
        let groupKey: String
        let groupMode: String
        let targetArchived: Bool
        let scopeArchived: Bool
        let isConversation: Bool
        let conversationId: String?
    }
    private var groupArchiveActionMap: [Int: GroupArchiveActionInfo] = [:]
    private var groupHistoryActionMap: [Int: (groupKey: String, mode: String, expand: Bool)] = [:]
    private var searchRestActionMap: [Int: String] = [:]
    private var copyIdActionMap: [Int: String] = [:]
    private var jumpTaskActionMap: [Int: (task: DispatchTaskSummary, isCaller: Bool)] = [:]

    /// 自动化测试可注入钩子（生产态均为 nil；测试态零副作用拦截详情加载、剪贴板复制与宿主跳转）
    var detailLoaderOverrideForTesting: ((_ key: String, _ token: UInt64, _ completion: @escaping (DispatchTaskDetail) -> Void) -> Void)?
    var copyTaskIdHandlerForTesting: ((String) -> Void)?
    var jumpHandlerOverrideForTesting: ((_ kind: String, _ task: DispatchTaskSummary) -> Void)?

    private func effectiveTaskGroupMode() -> String {
        SynapseConfigStore.normalizeTaskGroupBy(renderGroupModeOverride ?? SynapseConfigStore.taskGroupBy())
    }
    private func groupStateKey(_ key: String) -> String { (showArchivedTasks ? "arch|" : "act|") + key }
    private func historyStateKey(mode: String, groupKey: String) -> String { "\(showArchivedTasks ? "arch" : "act")|\(mode)|\(groupKey)" }
    private func detailKey(forTask taskId: String) -> String { "task:\(taskId)" }
    private func detailKey(forConversation convId: String, messageId: String) -> String { "conv:\(convId):msg:\(messageId)" }
    private func setGroupExpanded(_ key: String, _ expanded: Bool) {
        groupExpandState[groupStateKey(key)] = expanded
        guard !disableExpandPersistence else { return }
        // 控制体积：只保留最近 500 条记录
        if groupExpandState.count > 500 {
            for k in groupExpandState.keys.prefix(groupExpandState.count - 500) { groupExpandState.removeValue(forKey: k) }
        }
        UserDefaults.standard.set(groupExpandState, forKey: MainConsoleWindowController.groupExpandDefaultsKey)
    }

    // Tab 3: 权限与守护诊断（含 R14 可折叠平铺宿主桥接管理）
    private enum HostBridgeTileAction {
        case apply
        case remove
    }

    private var permScrollView: NSScrollView?
    private var permDocView: FlippedView?
    private var axTitleLabel: NSTextField?
    private var axSubLabel: NSTextField?
    private var axStatusLabel: NSTextField?
    private var axGrantButton: NSButton?
    private var scTitleLabel: NSTextField?
    private var scSubLabel: NSTextField?
    private var scStatusLabel: NSTextField?
    private var scGrantButton: NSButton?
    private var hostBridgeCard: NSView?
    private var hostBridgeHeaderRow: ClickableCardView?
    private var hostBridgeChevronLabel: NSTextField?
    private var hostIntTitleLabel: NSTextField?
    private var hostIntSubLabel: NSTextField?
    private var hostIntButton: NSButton?
    private var hostBridgeDrawer: NSView?
    private var hostBridgeFeedbackBanner: NSView?
    private var hostBridgeFeedbackLabel: NSTextField?
    private var hostBridgeGridContainer: NSView?
    private var hostBridgeHeaderBottomConstraint: NSLayoutConstraint?
    private var hostBridgeDrawerConstraints: [NSLayoutConstraint] = []
    private var hostBridgeExpanded: Bool = false
    private var hostBridgeSnapshot: HostBridgeSnapshot? = nil
    private var hostBridgeLoadFailed: Bool = false
    private var hostBridgeLastCols: Int = 0
    private var hostBridgeFeedback: (zh: String, en: String, isWarning: Bool)? = nil
    private var isRefreshingHostInt = false
    private var lastHostIntCheck: TimeInterval = 0
    private var inFlightBridgeHosts: Set<String> = []
    private var isBatchBridging: Bool = false
    private var hostBridgeRefreshSeq: UInt64 = 0
    private let hostBridgeQueue = DispatchQueue(label: "local.agent-synapse.host-bridge", qos: .userInitiated)
    private var hostBridgeActionMap: [Int: (hostId: String, kind: HostBridgeTileAction)] = [:]

    /// R14 宿主桥接自动化测试钩子（生产态均为 nil；不弹窗阻塞且完整覆盖确认、预览与执行链路）
    var bridgeSnapshotLoaderForTesting: (() -> HostBridgeSnapshot?)?
    var bridgePreviewLoaderForTesting: ((_ hostId: String) -> HostBridgeRemovePreview?)?
    var bridgeConfirmHandlerForTesting: ((_ preview: HostBridgeRemovePreview, _ alert: NSAlert) -> Bool)?
    var bridgeActionRunnerForTesting: ((_ action: String, _ hostId: String?, _ confirmLegacyToken: String?) -> HostBridgeActionResult)?

    var isHostBridgeExpandedForTesting: Bool { hostBridgeExpanded }
    var currentHostBridgeSnapshotForTesting: HostBridgeSnapshot? { hostBridgeSnapshot }
    var currentHostBridgeFeedbackForTesting: String {
        if let fb = hostBridgeFeedback {
            return L10n.t(fb.zh, fb.en)
        }
        return hostBridgeFeedbackLabel?.stringValue ?? ""
    }

    private var daemonTitleLabel: NSTextField?
    private var daemonDescLabel: NSTextField?
    private var daemonStatusLabel: NSTextField?
    private var tipTitleLabel: NSTextField?
    private var tipBodyLabel: NSTextField?
    private var permHintLabel: NSTextField?
    private var resetTCCButton: NSButton?
    private var revealAppButton: NSButton?
    private var permRefreshButton: NSButton?
    private var relaunchButton: NSButton?

    var onWindowClosed: (() -> Void)?
    var onLanguageChanged: (() -> Void)?

    // MARK: - 主题色板

    private let bgMain = NSColor(calibratedRed: 0.080, green: 0.090, blue: 0.115, alpha: 1)
    private let bgSidebar = NSColor(calibratedRed: 0.062, green: 0.070, blue: 0.092, alpha: 1)
    private let bgCard = NSColor.white.withAlphaComponent(0.055)
    private let borderCard = NSColor.white.withAlphaComponent(0.10)
    private let accentGreen = NSColor(calibratedRed: 0.22, green: 0.89, blue: 0.62, alpha: 1)
    private let accentPurple = NSColor(calibratedRed: 0.56, green: 0.48, blue: 1.00, alpha: 1)
    private let accentAmber = NSColor(calibratedRed: 0.98, green: 0.72, blue: 0.24, alpha: 1)
    private let accentCyan = NSColor(calibratedRed: 0.30, green: 0.82, blue: 0.98, alpha: 1)
    private let accentRed = NSColor(calibratedRed: 0.96, green: 0.38, blue: 0.42, alpha: 1)

    private func modeAccent(_ mode: String) -> NSColor {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app": return accentGreen
        case "tui": return accentCyan
        case "cli": return accentPurple
        case "acp": return accentCyan
        default: return accentAmber
        }
    }

    /// 供深色模式下按钮/分段选中态使用的深饱和底色（与图例/突触同色系且保证白字高对比度）
    private func modeControlBezel(_ mode: String) -> NSColor {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app": return NSColor(calibratedRed: 0.13, green: 0.62, blue: 0.44, alpha: 1)
        case "tui": return NSColor(calibratedRed: 0.12, green: 0.56, blue: 0.68, alpha: 1)
        case "cli": return NSColor(calibratedRed: 0.42, green: 0.35, blue: 0.82, alpha: 1)
        case "acp": return NSColor(calibratedRed: 0.14, green: 0.54, blue: 0.76, alpha: 1)
        case "auto": return NSColor(calibratedRed: 0.15, green: 0.54, blue: 0.52, alpha: 1)
        default: return NSColor(calibratedRed: 0.74, green: 0.49, blue: 0.12, alpha: 1)
        }
    }

    private func makeLabel(_ text: String, size: CGFloat, weight: NSFont.Weight = .regular, color: NSColor = .white) -> NSTextField {
        let field = NSTextField(labelWithString: text)
        field.translatesAutoresizingMaskIntoConstraints = false
        field.font = .systemFont(ofSize: size, weight: weight)
        field.textColor = color
        field.usesSingleLineMode = true
        field.maximumNumberOfLines = 1
        field.lineBreakMode = .byTruncatingTail
        field.cell?.truncatesLastVisibleLine = true
        // 低于 windowSizeStayPut (500)，确保任何长标题或提示文字都不会把窗口自动撑大
        field.setContentCompressionResistancePriority(.init(249), for: .horizontal)
        return field
    }

    private func makeCard() -> NSView {
        let v = NSView()
        v.translatesAutoresizingMaskIntoConstraints = false
        v.wantsLayer = true
        v.layer?.cornerRadius = 11
        v.layer?.backgroundColor = bgCard.cgColor
        v.layer?.borderColor = borderCard.cgColor
        v.layer?.borderWidth = 0.85
        return v
    }

    // MARK: - 生命周期与显示

    var isWindowVisible: Bool {
        guard let w = window else { return false }
        return w.isVisible && !w.isMiniaturized
    }

    func hideForJump() {
        window?.orderOut(nil)
    }

    func show(tab: ConsoleTab? = nil) {
        if window == nil {
            buildWindow()
        }
        NSApp.setActivationPolicy(.regular)
        if let icon = NSImage(named: NSImage.applicationIconName) {
            NSApp.applicationIconImage = icon
        }
        if window?.isMiniaturized == true {
            window?.deminiaturize(nil)
        }

        if let tab {
            selectTab(tab)
            hasSelectedInitialTab = true
        } else if !hasSelectedInitialTab {
            let perms = Permissions.check(prompt: false)
            selectTab(perms.ready ? .routing : .permissions)
            hasSelectedInitialTab = true
        }

        applyLocalization()
        refreshAll(forceTasksRedraw: true)
        bringToFront(centerWindow: !(window?.isVisible ?? false))
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.18) { [weak self] in
            self?.bringToFront(centerWindow: false)
        }
    }

    func hideToMenuBar() {
        if window?.styleMask.contains(.fullScreen) == true {
            window?.toggleFullScreen(nil)
        }
        window?.orderOut(nil)
        onWindowClosed?()
        NSApp.hide(nil)
    }

    func windowWillClose(_ notification: Notification) {
        onWindowClosed?()
    }

    func windowWillUseStandardFrame(_ window: NSWindow, defaultFrame newFrame: NSRect) -> NSRect {
        newFrame
    }

    func windowDidResize(_ notification: Notification) {
        guard hostBridgeExpanded else { return }
        let targetCols = computeHostBridgeGridColumns()
        if targetCols != hostBridgeLastCols {
            rebuildHostBridgeGrid(preserveScroll: true)
        }
    }

    /// 离线示例快照：8 家宿主全部受管 MCP 接入（用于离线渲染与几何零重叠校验，纯内存）
    static func makeDemoHostBridgeSnapshotAllConnected() -> HostBridgeSnapshot {
        let baseMeta: [(id: String, title: String, mcpFile: String)] = [
            ("claude", "Claude Code", "~/.claude.json"),
            ("codex", "Codex", "~/.codex/config.toml"),
            ("cursor", "Cursor", "~/.cursor/mcp.json"),
            ("agy", "Antigravity", "~/.gemini/config/mcp_config.json"),
            ("opencode", "OpenCode", "~/.config/opencode/opencode.json"),
            ("windsurf", "Windsurf", "~/.codeium/windsurf/mcp_config.json"),
            ("gemini", "Gemini CLI", "~/.gemini/settings.json"),
            ("zcode", "ZCode", "~/.zcode/cli/config.json"),
        ]
        let items = baseMeta.map { m in
            HostBridgeItem(
                id: m.id,
                title: m.title,
                installed: true,
                disabled: false,
                mcpConfigured: true,
                mcpOwnership: "managed_unmodified",
                mcpSharedWith: [],
                legacyConfirmable: false,
                bridgeState: .connected,
                hasManagedMcp: true,
                canCancelManaged: true,
                statusDetail: "ok",
                mcpFile: m.mcpFile,
                ready: true
            )
        }
        return HostBridgeSnapshot(
            hosts: SynapseConfigStore.orderedBridgeHosts(items),
            totalHostsCount: 8,
            installedCount: 8,
            enabledInstalledCount: 8,
            disabledCount: 0,
            readyCount: 8,
            bridgedHostsCount: 8,
            ledgerCorrupted: false
        )
    }

    /// 离线示例快照：本机 0 家已安装宿主（验证清晰空态与禁用批量）
    static func makeDemoHostBridgeSnapshotEmpty() -> HostBridgeSnapshot {
        HostBridgeSnapshot(hosts: [], ledgerCorrupted: false)
    }

    /// 离线示例快照：本机 1 家已安装宿主（Claude Code 已安装未桥接，验证分母 0/1 与单格无占位）
    static func makeDemoHostBridgeSnapshotSingle() -> HostBridgeSnapshot {
        let items: [HostBridgeItem] = [
            HostBridgeItem(
                id: "claude", title: "Claude Code", installed: true, disabled: false,
                mcpConfigured: false, mcpOwnership: "absent", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .disconnected, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "disconnected", mcpFile: "~/.claude.json", ready: false
            ),
        ]
        return HostBridgeSnapshot(hosts: items, ledgerCorrupted: false)
    }

    /// 离线示例快照：本机部分安装宿主（仅安装 Claude Code / Codex / Antigravity / OpenCode 4 家，分母严格为 4，仅 MCP 语义）
    static func makeDemoHostBridgeSnapshotLocalSubset() -> HostBridgeSnapshot {
        let items: [HostBridgeItem] = [
            HostBridgeItem(
                id: "claude", title: "Claude Code", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "managed_unmodified", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connected, hasManagedMcp: true, canCancelManaged: true,
                statusDetail: "ok", mcpFile: "~/.claude.json", ready: true
            ),
            HostBridgeItem(
                id: "codex", title: "Codex", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "unverified_provenance", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connectedExternal, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "external_unmanaged", mcpFile: "~/.codex/config.toml", ready: true
            ),
            HostBridgeItem(
                id: "agy", title: "Antigravity", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "managed_unmodified", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connected, hasManagedMcp: true, canCancelManaged: true,
                statusDetail: "ok", mcpFile: "~/.gemini/config/mcp_config.json", ready: true
            ),
            HostBridgeItem(
                id: "opencode", title: "OpenCode", installed: true, disabled: false,
                mcpConfigured: false, mcpOwnership: "absent", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .disconnected, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "disconnected", mcpFile: "~/.config/opencode/opencode.json", ready: false
            ),
        ]
        return HostBridgeSnapshot(hosts: items, ledgerCorrupted: false)
    }

    /// 离线示例快照：8 家全安装仅 MCP 边界对照（已接入、可信历史旧项、用户已修改外部、非托管外部、未接入、路由已禁用、配置损坏）
    static func makeDemoHostBridgeSnapshotMixedStates() -> HostBridgeSnapshot {
        let items: [HostBridgeItem] = [
            HostBridgeItem(
                id: "claude", title: "Claude Code", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "managed_unmodified", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connected, hasManagedMcp: true, canCancelManaged: true,
                statusDetail: "ok", mcpFile: "~/.claude.json", ready: true
            ),
            HostBridgeItem(
                id: "codex", title: "Codex", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "unverified_provenance", mcpSharedWith: [], legacyConfirmable: true,
                bridgeState: .connectedExternal, hasManagedMcp: false, canCancelManaged: true,
                statusDetail: "legacy_confirmable", mcpFile: "~/.codex/config.toml", ready: true
            ),
            HostBridgeItem(
                id: "cursor", title: "Cursor", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "modified_by_user", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connectedExternal, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "modified_by_user", mcpFile: "~/.cursor/mcp.json", ready: true
            ),
            HostBridgeItem(
                id: "agy", title: "Antigravity", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "managed_unmodified", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connected, hasManagedMcp: true, canCancelManaged: true,
                statusDetail: "ok", mcpFile: "~/.gemini/config/mcp_config.json", ready: true
            ),
            HostBridgeItem(
                id: "opencode", title: "OpenCode", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "unverified_provenance", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connectedExternal, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "external_unmanaged", mcpFile: "~/.config/opencode/opencode.json", ready: true
            ),
            HostBridgeItem(
                id: "windsurf", title: "Windsurf", installed: true, disabled: false,
                mcpConfigured: false, mcpOwnership: "absent", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .disconnected, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "disconnected", mcpFile: "~/.codeium/windsurf/mcp_config.json", ready: false
            ),
            HostBridgeItem(
                id: "gemini", title: "Gemini CLI", installed: true, disabled: true,
                mcpConfigured: true, mcpOwnership: "managed_unmodified", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .connected, hasManagedMcp: true, canCancelManaged: true,
                statusDetail: "disabled_route", mcpFile: "~/.gemini/settings.json", ready: false
            ),
            HostBridgeItem(
                id: "zcode", title: "ZCode", installed: true, disabled: false,
                mcpConfigured: false, mcpOwnership: "corrupted", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .conflict, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "corrupted_config", mcpFile: "~/.zcode/cli/config.json", ready: false
            ),
        ]
        return HostBridgeSnapshot(hosts: items, ledgerCorrupted: false)
    }

    /// 离线示例快照：共享配置保护、已禁用未桥接与账本损坏边界对照（纯内存自测用）
    static func makeDemoHostBridgeSnapshotBoundaryGuards() -> HostBridgeSnapshot {
        let items: [HostBridgeItem] = [
            HostBridgeItem(
                id: "claude", title: "Claude Code", installed: true, disabled: false,
                mcpConfigured: true, mcpOwnership: "managed_unmodified", mcpSharedWith: ["cursor"], legacyConfirmable: false,
                bridgeState: .connected, hasManagedMcp: true, canCancelManaged: false,
                statusDetail: "shared_config", mcpFile: "~/.claude.json", ready: true
            ),
            HostBridgeItem(
                id: "windsurf", title: "Windsurf", installed: true, disabled: true,
                mcpConfigured: false, mcpOwnership: "absent", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .disconnected, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "disabled_route", mcpFile: "~/.codeium/windsurf/mcp_config.json", ready: false
            ),
            HostBridgeItem(
                id: "zcode", title: "ZCode", installed: true, disabled: false,
                mcpConfigured: false, mcpOwnership: "managed_unmodified", mcpSharedWith: [], legacyConfirmable: false,
                bridgeState: .conflict, hasManagedMcp: false, canCancelManaged: false,
                statusDetail: "corrupted_ledger", mcpFile: "~/.zcode/cli/config.json", ready: false
            ),
        ]
        return HostBridgeSnapshot(hosts: items, ledgerCorrupted: true)
    }

    /// 权限页旧术语黑名单（严禁在任何标签、按钮、摘要或悬停提示中再出现）
    static let forbiddenLegacySkillTerms: [String] = [
        "缺 Skill", "No Skill", "缺 MCP", "No MCP",
        "补齐", "清理已托管", "部分接入",
        "MCP + 独立 Skill", "MCP + Standalone Skill", "MCP + Skill",
        "独立 Skill", "Standalone Skill", "Skill 未安装",
        "Skill ✓", "Skill —", "Skill 外部", "Skill Ext", "Skill 损坏", "Skill Corrupt",
    ]

    /// 权限与宿主桥接页几何零重叠与零旧术语自检：校验 680/820/920 中英文下全部场景的网格顺序、行高、零重叠、零越界、零旧术语与滚动保留
    static func verifyPermissionsBridgeLayoutNoOverlap() -> (ok: Bool, detail: String) {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.buildWindow()
        guard let win = ctrl.window, let root = win.contentView else { return (false, "no_window") }
        let prevOverride = L10n.overrideLang
        defer { L10n.overrideLang = prevOverride }

        func collectSubviews<T: NSView>(of view: NSView, as type: T.Type) -> [T] {
            var res: [T] = []
            for sub in view.subviews {
                if let typed = sub as? T { res.append(typed) }
                res.append(contentsOf: collectSubviews(of: sub, as: type))
            }
            return res
        }

        let perms = PermissionReport(accessibility: true, screenRecording: true, ready: true, guidance: [])
        let snapEmpty = makeDemoHostBridgeSnapshotEmpty()
        let snapSingle = makeDemoHostBridgeSnapshotSingle()
        let snapSubset = makeDemoHostBridgeSnapshotLocalSubset()
        let snapMixed = makeDemoHostBridgeSnapshotMixedStates()
        let snapGuards = makeDemoHostBridgeSnapshotBoundaryGuards()
        let snapAll = makeDemoHostBridgeSnapshotAllConnected()

        let scenarios: [(name: String, expanded: Bool, snapshot: HostBridgeSnapshot)] = [
            ("collapsed_subset", false, snapSubset),
            ("expanded_empty", true, snapEmpty),
            ("expanded_single", true, snapSingle),
            ("expanded_subset", true, snapSubset),
            ("expanded_mixed_8", true, snapMixed),
            ("expanded_guards_3", true, snapGuards),
            ("expanded_all_8", true, snapAll),
        ]

        for lang in [AppLang.zh, AppLang.en] {
            for width in [680.0, 820.0, 920.0] {
                for sc in scenarios {
                    let tag = "\(lang.rawValue)_\(Int(width))_\(sc.name)"
                    win.setContentSize(NSSize(width: width, height: 820))
                    L10n.overrideLang = lang
                    ctrl.selectTab(.permissions)
                    ctrl.applyLocalization()
                    ctrl.refreshPermissionsTab(perms: perms)
                    ctrl.setHostBridgeSnapshotForRender(sc.snapshot, expanded: sc.expanded)
                    root.layoutSubtreeIfNeeded()

                    guard let header = ctrl.hostBridgeHeaderRow,
                          let card = ctrl.hostBridgeCard,
                          let chevron = ctrl.hostBridgeChevronLabel,
                          let titleLbl = ctrl.hostIntTitleLabel,
                          let subLbl = ctrl.hostIntSubLabel,
                          let connectAllBtn = ctrl.hostIntButton else {
                        return (false, "missing_header_views_\(tag)")
                    }

                    // 0. 严检整个权限页零旧 Skill / 补齐 / 清理已托管 / 部分接入术语
                    if let permTab = ctrl.tabViews.indices.contains(ConsoleTab.permissions.rawValue) ? ctrl.tabViews[ConsoleTab.permissions.rawValue] : nil {
                        var visibleTexts: [String] = []
                        for tf in collectSubviews(of: permTab, as: NSTextField.self) where !tf.isHidden {
                            visibleTexts.append(tf.stringValue)
                            if let tip = tf.toolTip { visibleTexts.append(tip) }
                        }
                        for btn in collectSubviews(of: permTab, as: NSButton.self) where !btn.isHidden {
                            visibleTexts.append(btn.title)
                            if let tip = btn.toolTip { visibleTexts.append(tip) }
                        }
                        for v in collectSubviews(of: permTab, as: NSView.self) where !v.isHidden {
                            if let tip = v.toolTip { visibleTexts.append(tip) }
                        }
                        for text in visibleTexts {
                            for bad in forbiddenLegacySkillTerms {
                                if text.contains(bad) {
                                    return (false, "forbidden_legacy_term_\(bad)_in_\(tag):\(text)")
                                }
                            }
                        }
                    }

                    // 1. 折叠指示方向、分母、MCP-only 与重载说明校验（严格使用本机已安装集合作为分母，绝不堆砌宿主名）
                    let expectedChevron = sc.expanded ? "▾" : "▸"
                    if chevron.stringValue != expectedChevron {
                        return (false, "bad_chevron_\(tag)_got_\(chevron.stringValue)")
                    }
                    let expectedCountFrag: String
                    if sc.snapshot.availableCount == 0 {
                        expectedCountFrag = lang == .zh ? "0/0" : "(0/0)"
                        if connectAllBtn.isEnabled {
                            return (false, "connectAll_should_disable_on_zero_\(tag)")
                        }
                    } else {
                        expectedCountFrag = lang == .zh
                            ? "已接入 \(sc.snapshot.availableBridgedCount)/\(sc.snapshot.availableCount)"
                            : "Bridged \(sc.snapshot.availableBridgedCount)/\(sc.snapshot.availableCount)"
                        if !connectAllBtn.isEnabled {
                            return (false, "connectAll_should_enable_\(tag)")
                        }
                        let hasReloadCue = lang == .zh
                            ? (subLbl.stringValue.contains("重载") || subLbl.stringValue.contains("重启"))
                            : (subLbl.stringValue.lowercased().contains("reload") || subLbl.stringValue.lowercased().contains("restart"))
                        if !hasReloadCue || !subLbl.stringValue.contains("MCP") {
                            return (false, "summary_missing_mcp_or_reload_cue_\(tag):\(subLbl.stringValue)")
                        }
                    }
                    if !subLbl.stringValue.contains(expectedCountFrag) {
                        return (false, "bad_summary_\(tag)_got_\(subLbl.stringValue)")
                    }
                    if subLbl.stringValue.contains("Antigravity") || subLbl.stringValue.contains("Windsurf") {
                        return (false, "summary_lists_host_names_\(tag)_\(subLbl.stringValue)")
                    }

                    // 2. 顶部行零重叠、按钮零截断、零越界
                    let headerItems: [(String, NSView)] = [
                        ("chevron", chevron),
                        ("title", titleLbl),
                        ("sub", subLbl),
                        ("connectAll", connectAllBtn),
                    ]
                    var hRects: [(String, NSRect)] = []
                    for (n, v) in headerItems {
                        let r = v.convert(v.bounds, to: header)
                        if r.width <= 1 || r.height <= 1 {
                            return (false, "header_zero_\(n)_\(tag)")
                        }
                        if r.minX < -0.5 || r.maxX > header.bounds.width + 0.5 || r.minY < -0.5 || r.maxY > header.bounds.height + 0.5 {
                            return (false, "header_oob_\(n)_\(tag)")
                        }
                        hRects.append((n, r))
                    }
                    for i in 0..<hRects.count {
                        for j in (i + 1)..<hRects.count {
                            let inter = hRects[i].1.intersection(hRects[j].1)
                            if !inter.isNull && inter.width > 0.5 && inter.height > 0.5 {
                                return (false, "header_overlap_\(hRects[i].0)_\(hRects[j].0)_\(tag)")
                            }
                        }
                    }
                    if connectAllBtn.frame.width + 0.5 < connectAllBtn.fittingSize.width {
                        return (false, "connectAll_truncated_\(tag)_got_\(Int(connectAllBtn.frame.width))_need_\(Int(connectAllBtn.fittingSize.width))")
                    }

                    // 3. 底部工具栏按钮零重叠零截断
                    let footerBtns: [(String, NSButton?)] = [
                        ("resetTCC", ctrl.resetTCCButton),
                        ("revealApp", ctrl.revealAppButton),
                        ("permRefresh", ctrl.permRefreshButton),
                        ("relaunch", ctrl.relaunchButton),
                    ]
                    var fRects: [(String, NSRect)] = []
                    for (n, optB) in footerBtns {
                        guard let b = optB, let sup = b.superview else { return (false, "missing_footer_\(n)_\(tag)") }
                        if b.frame.width + 0.5 < b.fittingSize.width {
                            return (false, "footer_truncated_\(n)_\(tag)_got_\(Int(b.frame.width))_need_\(Int(b.fittingSize.width))")
                        }
                        let r = b.convert(b.bounds, to: sup)
                        if r.minX < -0.5 || r.maxX > sup.bounds.width + 0.5 {
                            return (false, "footer_oob_\(n)_\(tag)")
                        }
                        fRects.append((n, r))
                    }
                    for i in 0..<fRects.count {
                        for j in (i + 1)..<fRects.count {
                            let inter = fRects[i].1.intersection(fRects[j].1)
                            if !inter.isNull && inter.width > 0.5 && inter.height > 0.5 {
                                return (false, "footer_overlap_\(fRects[i].0)_\(fRects[j].0)_\(tag)")
                            }
                        }
                    }

                    // 4. 折叠态 vs 展开态网格检查
                    if !sc.expanded {
                        if ctrl.hostBridgeDrawer?.superview != nil {
                            return (false, "drawer_mounted_when_collapsed_\(tag)")
                        }
                        continue
                    }

                    guard let grid = ctrl.hostBridgeGridContainer, ctrl.hostBridgeDrawer?.superview != nil else {
                        return (false, "drawer_missing_when_expanded_\(tag)")
                    }
                    let tiles = collectSubviews(of: grid, as: NSView.self).filter {
                        $0.identifier?.rawValue.hasPrefix("host-bridge-tile:") == true
                    }
                    let expectedCount = sc.snapshot.availableCount
                    if expectedCount == 0 {
                        if !tiles.isEmpty {
                            return (false, "expected_0_tiles_got_\(tiles.count)_\(tag)")
                        }
                        let hasEmptyState = collectSubviews(of: grid, as: NSView.self).contains {
                            $0.identifier?.rawValue == "host-bridge-empty-state"
                        }
                        if !hasEmptyState {
                            return (false, "missing_empty_state_\(tag)")
                        }
                        continue
                    }
                    if tiles.count != expectedCount {
                        return (false, "expected_\(expectedCount)_tiles_got_\(tiles.count)_\(tag)")
                    }

                    // 按卡片坐标系（FlippedView 内从上到下 minY 递增，再从左到右 minX 递增）校验顺序严格匹配 availableHosts
                    guard let doc = ctrl.permDocView else { return (false, "missing_perm_doc_\(tag)") }
                    let tileRectsInDoc: [(id: String, tile: NSView, rectInDoc: NSRect, rectInCard: NSRect)] = tiles.map { t in
                        let id = String((t.identifier?.rawValue ?? "").dropFirst("host-bridge-tile:".count))
                        return (id, t, t.convert(t.bounds, to: doc), t.convert(t.bounds, to: card))
                    }
                    let sortedVisualIds = tileRectsInDoc.sorted { a, b in
                        if abs(a.rectInDoc.minY - b.rectInDoc.minY) > 4.0 {
                            return a.rectInDoc.minY < b.rectInDoc.minY
                        }
                        return a.rectInDoc.minX < b.rectInDoc.minX
                    }.map(\.id)
                    let expectedOrder = sc.snapshot.availableHosts.map(\.id)
                    if sortedVisualIds != expectedOrder {
                        return (false, "order_mismatch_\(tag)_got_\(sortedVisualIds)_want_\(expectedOrder)")
                    }

                    // 检查各格两两零重叠、不越出 hostBridgeCard、同排等高、正常按钮文案严格收敛为 桥接 / 取消桥接（Bridge / Disconnect）
                    let allowedActionTitles: Set<String> = lang == .zh ? ["桥接", "取消桥接"] : ["Bridge", "Disconnect"]
                    for i in 0..<tileRectsInDoc.count {
                        let a = tileRectsInDoc[i]
                        if a.rectInCard.width < 160 || a.rectInCard.height < 75 {
                            return (false, "tile_too_small_\(a.id)_\(tag)_\(Int(a.rectInCard.width))x\(Int(a.rectInCard.height))")
                        }
                        if a.rectInCard.minX < -0.5 || a.rectInCard.maxX > card.bounds.width + 0.5 ||
                           a.rectInCard.minY < -0.5 || a.rectInCard.maxY > card.bounds.height + 0.5 {
                            return (false, "tile_oob_\(a.id)_\(tag)")
                        }
                        for j in (i + 1)..<tileRectsInDoc.count {
                            let b = tileRectsInDoc[j]
                            let inter = a.rectInDoc.intersection(b.rectInDoc)
                            if !inter.isNull && inter.width > 0.5 && inter.height > 0.5 {
                                return (false, "tile_overlap_\(a.id)_\(b.id)_\(tag)")
                            }
                            if abs(a.rectInDoc.minY - b.rectInDoc.minY) <= 2.0 && abs(a.rectInDoc.height - b.rectInDoc.height) > 1.5 {
                                return (false, "row_height_mismatch_\(a.id)_\(b.id)_\(tag)")
                            }
                        }

                        let tile = a.tile
                        let buttons = collectSubviews(of: tile, as: NSButton.self).filter { !$0.isHidden }
                        let labels = collectSubviews(of: tile, as: NSTextField.self).filter { !$0.isHidden }
                        guard let host = sc.snapshot.host(id: a.id),
                              let state = labels.first(where: { $0.identifier?.rawValue == "host-bridge-state:\(a.id)" }),
                              let button = buttons.first, buttons.count == 1 else {
                            return (false, "tile_missing_status_or_action_\(a.id)_\(tag)")
                        }
                        // 正常接入只显示名称和配置状态，路由禁用标签独立保留。旧版接入的区别只在移除预览中解释。
                        if labels.count != (host.disabled ? 3 : 2) || state.frame.width + 1 < state.intrinsicContentSize.width {
                            return (false, "tile_extra_or_truncated_label_\(a.id)_\(tag)")
                        }
                        let configured = lang == .zh ? "MCP 已配置" : "MCP configured"
                        if host.canCancelManaged {
                            let tips = [tile.toolTip, button.toolTip].compactMap { $0 }.joined(separator: "\n")
                            guard state.stringValue == configured, state.textColor == ctrl.accentGreen,
                                  button.isEnabled, button.identifier?.rawValue == "host-bridge-remove:\(a.id)",
                                  !tips.contains(host.mcpOwnership), !tips.contains("历史接入"), !tips.contains("可信历史"), !tips.contains("二次确认"),
                                  !tips.lowercased().contains("legacy") else {
                                return (false, "tile_inconsistent_configured_state_\(a.id)_\(tag)")
                            }
                        } else if host.bridgeState != .disconnected {
                            guard !button.isEnabled, ctrl.hostBridgeActionMap[button.tag] == nil, button.toolTip?.isEmpty == false,
                                  state.stringValue != configured else {
                                return (false, "tile_missing_protection_\(a.id)_\(tag)")
                            }
                        }
                        for btn in buttons {
                            let bid = btn.identifier?.rawValue ?? ""
                            if bid.hasPrefix("host-bridge-apply:") || bid.hasPrefix("host-bridge-remove:") {
                                if !allowedActionTitles.contains(btn.title) {
                                    return (false, "tile_nonstandard_action_title_\(a.id)_\(btn.title)_\(tag)")
                                }
                            }
                            if btn.frame.width + 0.5 < btn.fittingSize.width {
                                return (false, "tile_btn_truncated_\(a.id)_\(btn.title)_\(tag)_got_\(Int(btn.frame.width))_need_\(Int(btn.fittingSize.width))")
                            }
                            let br = btn.convert(btn.bounds, to: tile)
                            if br.minX < -0.5 || br.maxX > tile.bounds.width + 0.5 || br.minY < -0.5 || br.maxY > tile.bounds.height + 0.5 {
                                return (false, "tile_btn_oob_\(a.id)_\(btn.title)_\(tag)")
                            }
                        }
                        var byParent: [ObjectIdentifier: [NSView]] = [:]
                        let leaves: [NSView] = labels
                            + buttons
                            + collectSubviews(of: tile, as: AgentBadgeView.self).filter { !$0.isHidden }
                        for v in leaves {
                            guard let p = v.superview else { continue }
                            byParent[ObjectIdentifier(p), default: []].append(v)
                        }
                        for (_, siblings) in byParent {
                            for pIdx in 0..<siblings.count {
                                let r1 = siblings[pIdx].frame
                                if r1.width <= 1 || r1.height <= 1 {
                                    return (false, "tile_leaf_zero_\(a.id)_\(tag)")
                                }
                                for qIdx in (pIdx + 1)..<siblings.count {
                                    let inter = r1.intersection(siblings[qIdx].frame)
                                    if !inter.isNull && inter.width > 0.5 && inter.height > 0.5 {
                                        return (false, "tile_inner_overlap_\(a.id)_\(tag)")
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 5. 滚动位置保持自检：在 680x630 下展开桥接卡片、向下滚动后触发刷新，断言滚动位置与展开态均被保留
        win.setContentSize(NSSize(width: 680, height: 630))
        L10n.overrideLang = .zh
        ctrl.selectTab(.permissions)
        ctrl.applyLocalization()
        ctrl.setHostBridgeSnapshotForRender(snapMixed, expanded: true)
        root.layoutSubtreeIfNeeded()
        if let sv = ctrl.permScrollView, let doc = ctrl.permDocView {
            let maxY = max(0, doc.bounds.height - sv.contentView.bounds.height)
            if maxY > 30 {
                let targetY = min(80.0, maxY)
                sv.contentView.scroll(to: NSPoint(x: 0, y: targetY))
                sv.reflectScrolledClipView(sv.contentView)
                ctrl.refreshPermissionsTab(perms: perms)
                ctrl.applyHostBridgeSnapshot(snapMixed)
                root.layoutSubtreeIfNeeded()
                let afterY = sv.contentView.bounds.origin.y
                if abs(afterY - targetY) > 2.0 {
                    return (false, "scroll_jumped_before_\(Int(targetY))_after_\(Int(afterY))")
                }
                if !ctrl.hostBridgeExpanded {
                    return (false, "expanded_reset_after_refresh")
                }
            }
        }
        return (true, "ok")
    }

    private func bringToFront(centerWindow: Bool) {
        NSApp.activate(ignoringOtherApps: true)
        if centerWindow {
            window?.center()
        }
        window?.orderFrontRegardless()
        window?.makeKeyAndOrderFront(nil)
    }

    /// 布局与图标几何自检：在 680/820/920 宽度与中英文下断言零重叠、680 英文范围计数不截断、1 item 语法、展开含摘要卡片零重叠、冷启动首帧图标非空白（纯内存，不改 config.json 或 UserDefaults）
    static func verifyTasksLayoutNoOverlap() -> (ok: Bool, detail: String) {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.groupExpandState = [:]
        ctrl.buildWindow()
        guard let win = ctrl.window, let root = win.contentView else { return (false, "no_window") }
        let prevOverride = L10n.overrideLang
        defer { L10n.overrideLang = prevOverride }

        let nowTs = Int(Date().timeIntervalSince1970)
        // 构造含 16 条未归档（覆盖 Codex / AGY / ZCode / Claude、单条组与多条组、长标题、工作摘要、恢复诊断）+ 3 条已归档的合成数据
        var sampleTasks: [DispatchTaskSummary] = [
            DispatchTaskSummary(
                task: "a1b2c3d4e5f60718293a", mode: "desktop", transport: "desktop_app",
                callerAgent: "codex", callerSession: "c1", callerTitle: "Main",
                targetAgent: "agy", targetSession: "s1", sessionTitle: "AgentSynapse",
                isArchived: false, synapseArchivedAt: nil, status: "working", event: "working",
                recoveryState: "recovered_watching", recoveryReason: "watcher_resumed", recoveryAction: "none",
                updatedAt: nowTs - 12, groupId: nil, wakeMode: "app", cwd: nil, promptPreview: nil,
                workSummary: "修复并发误投、跨适配器旧摘要恢复、边界脱敏与窄窗顶部布局重叠",
                workSummaryFull: "修复并发误投、跨适配器旧摘要恢复、边界脱敏与窄窗顶部布局重叠",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "send-1234567890ab", mode: "send", transport: nil,
                callerAgent: "codex", callerSession: "c1", callerTitle: "Main",
                targetAgent: "agy", targetSession: "s1", sessionTitle: "AgentSynapse",
                isArchived: false, synapseArchivedAt: nil, status: "notified", event: nil,
                updatedAt: nowTs - 60, groupId: nil, wakeMode: "notify", cwd: nil, promptPreview: nil,
                workSummary: "通知核对订单归档状态", workSummaryFull: "通知核对订单归档状态",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "b2c3d4e5f60718293b01", mode: "desktop", transport: "cli",
                callerAgent: "agy", callerSession: "s1", callerTitle: "AgentSynapse",
                targetAgent: "codex", targetSession: "cx-single-01", sessionTitle: "客观评价 agent-synapse 项目",
                isArchived: false, synapseArchivedAt: nil, status: "done", event: "stop",
                updatedAt: nowTs - 90, groupId: nil, wakeMode: "cli", cwd: nil, promptPreview: nil,
                workSummary: "单条任务组摘要用于校验 1 item 语法与 Codex 图标首帧渲染",
                workSummaryFull: "单条任务组摘要用于校验 1 item 语法与 Codex 图标首帧渲染",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "c3d4e5f60718293c0001", mode: "desktop", transport: "desktop_app",
                callerAgent: "agy", callerSession: "s1", callerTitle: "AgentSynapse",
                targetAgent: "zcode", targetSession: "zc-01", sessionTitle: "ZCode Long Session Layout Shift Analysis",
                isArchived: false, synapseArchivedAt: nil, status: "woken", event: "stop",
                updatedAt: nowTs - 120, groupId: nil, wakeMode: "app", cwd: nil, promptPreview: nil,
                workSummary: "分析长会话布局偏移并补齐单测", workSummaryFull: "分析长会话布局偏移并补齐单测",
                resultFilePath: nil
            ),
        ]
        for i in 0..<12 {
            sampleTasks.append(DispatchTaskSummary(
                task: String(format: "d4e5f60718293d0000%02x", i), mode: "desktop", transport: "cli",
                callerAgent: "agy", callerSession: "s1", callerTitle: "AgentSynapse",
                targetAgent: "codex", targetSession: "cx-multi-02", sessionTitle: "Fix dispatch titles",
                isArchived: false, synapseArchivedAt: nil, status: "done", event: "stop",
                updatedAt: nowTs - 200 - i * 10, groupId: nil, wakeMode: "cli", cwd: nil, promptPreview: nil,
                workSummary: "检查第 \(i + 1) 条跨宿主派单摘要显示", workSummaryFull: "检查第 \(i + 1) 条跨宿主派单摘要显示",
                resultFilePath: nil
            ))
        }
        for i in 0..<3 {
            sampleTasks.append(DispatchTaskSummary(
                task: String(format: "e5f60718293e000000%02x", i), mode: "desktop", transport: "cli",
                callerAgent: "agy", callerSession: "s1", callerTitle: "AgentSynapse",
                targetAgent: "claude", targetSession: "cl-arch-01", sessionTitle: "Archived Claude Session",
                isArchived: false, synapseArchivedAt: nowTs - 500, status: "done", event: "stop",
                updatedAt: nowTs - 600 - i * 10, groupId: nil, wakeMode: "cli", cwd: nil, promptPreview: nil,
                workSummary: "已归档历史摘要 \(i + 1)", workSummaryFull: "已归档历史摘要 \(i + 1)",
                resultFilePath: nil
            ))
        }

        func collectSubviews<T: NSView>(of view: NSView, as type: T.Type) -> [T] {
            var res: [T] = []
            for sub in view.subviews {
                if let typed = sub as? T { res.append(typed) }
                res.append(contentsOf: collectSubviews(of: sub, as: type))
            }
            return res
        }

        // 清空图标缓存，验证冷启动首帧 680 中文图上全部组头图标（含 Codex）均有可见像素
        AgentIconResolver.invalidateCache()
        var checkedColdIcons = false
        ctrl.renderGroupModeOverride = "target"

        let demoDetail = DispatchTaskDetail(
            taskId: "a1b2c3d4e5f60718293a",
            requestToken: 1,
            isConversationMessageOnly: false,
            mode: "desktop",
            transport: "desktop_app",
            callerAgent: "codex",
            callerSession: "c1",
            targetAgent: "agy",
            targetSession: "s1",
            conversationId: nil,
            messageId: nil,
            replyToMessageId: nil,
            instructionText: "修复并发误投、跨适配器旧摘要恢复、边界脱敏与窄窗顶部布局重叠，并确认 680/820/920 下零约束冲突。",
            instructionSource: "prompt",
            executionStatus: "working",
            executionEvent: "working",
            deliveryState: "delivered_verified",
            wakeChannel: "desktop_app",
            receiptVerified: true,
            receiptDetail: "anchor_verified",
            resultText: "已完成核心修复并验证长文换行：\n1. 顶部未归档/已归档显示当前维度唯一会话数。\n2. 默认仅显示最近 3 条并提供展开更早记录与收起。\n3. 点击任务原位展开只读详情，绝不自动跳转或修改磁盘。",
            resultVerification: .verified,
            verificationNote: nil,
            errorReason: nil,
            createdAt: nowTs - 120,
            updatedAt: nowTs - 12,
            archivedAt: nil,
            canPreciseJumpToTask: false
        )

        for lang in [AppLang.zh, AppLang.en] {
            for width in [680.0, 820.0, 920.0] {
                for expandAll in [false, true] {
                    win.setContentSize(NSSize(width: width, height: 760))
                    L10n.overrideLang = lang
                    ctrl.showArchivedTasks = false
                    ctrl.renderForceExpandGroups = expandAll
                    ctrl.renderForceExpandHistory = expandAll
                    ctrl.setTaskDetailForRender(expandAll ? demoDetail : nil, forKey: expandAll ? "task:a1b2c3d4e5f60718293a" : nil)
                    ctrl.selectTab(.tasks)
                    ctrl.applyLocalization()
                    ctrl.recentTasksCache = sampleTasks
                    ctrl.refreshTasksTab(tasks: sampleTasks, force: true)
                    root.layoutSubtreeIfNeeded()

                    let namedViews: [(String, NSView?)] = [
                        ("scopeSeg", ctrl.taskScopeControl),
                        ("clearBtn", ctrl.taskClearButton),
                        ("openDirBtn", ctrl.openDirButton),
                        ("refreshBtn", ctrl.taskRefreshButton),
                        ("groupCap", ctrl.taskGroupCaption),
                        ("groupPop", ctrl.taskGroupPopup),
                        ("searchBox", ctrl.taskSearchField?.superview),
                        ("markAllRead", ctrl.markAllReadButton),
                        ("summary", ctrl.taskSummaryLabel),
                        ("statusSeg", ctrl.taskStatusFilterControl),
                    ]
                    var rects: [(String, NSRect)] = []
                    for (name, optV) in namedViews {
                        guard let v = optV, !v.isHidden else {
                            return (false, "missing_\(name)_\(lang.rawValue)_\(Int(width))")
                        }
                        let r = v.convert(v.bounds, to: root)
                        if r.width <= 1 || r.height <= 1 {
                            return (false, "zero_size_\(name)_\(lang.rawValue)_\(Int(width))")
                        }
                        rects.append((name, r))
                    }
                    for i in 0..<rects.count {
                        for j in (i + 1)..<rects.count {
                            let inter = rects[i].1.intersection(rects[j].1)
                            if !inter.isNull && inter.width > 0.5 && inter.height > 0.5 {
                                return (false, "overlap_\(rects[i].0)_\(rects[j].0)_\(lang.rawValue)_\(Int(width))")
                            }
                        }
                    }

                    // 严格断言 680/820/920 顶栏分段控件、状态筛选与操作按钮未发生截断
                    if let seg = ctrl.taskScopeControl {
                        let fit = seg.fittingSize
                        if seg.frame.width + 0.5 < fit.width {
                            return (false, "truncated_scopeSeg_\(lang.rawValue)_\(Int(width))_got_\(Int(seg.frame.width))_need_\(Int(fit.width))")
                        }
                    }
                    if let fSeg = ctrl.taskStatusFilterControl {
                        let fit = fSeg.fittingSize
                        if fSeg.frame.width + 0.5 < fit.width {
                            return (false, "truncated_statusSeg_\(lang.rawValue)_\(Int(width))_got_\(Int(fSeg.frame.width))_need_\(Int(fit.width))")
                        }
                    }
                    for (bName, optBtn) in [("clearBtn", ctrl.taskClearButton), ("openDirBtn", ctrl.openDirButton), ("refreshBtn", ctrl.taskRefreshButton), ("markAllRead", ctrl.markAllReadButton)] {
                        if let btn = optBtn, btn.frame.width + 0.5 < btn.fittingSize.width {
                            return (false, "truncated_\(bName)_\(lang.rawValue)_\(Int(width))_got_\(Int(btn.frame.width))_need_\(Int(btn.fittingSize.width))")
                        }
                    }

                    // 英文单复数语法断言（1 task vs N tasks，绝不出现 1 tasks / 1 items / 1 sessions）
                    if lang == .en, let stack = ctrl.taskStackView {
                        let labels = collectSubviews(of: stack, as: NSTextField.self).map(\.stringValue)
                        if labels.contains(where: { $0.contains("1 items") || $0.contains("1 tasks") || $0.contains("1 sessions") || $0.contains("1 messages") }) {
                            return (false, "plural_bug_\(Int(width))")
                        }
                        if !labels.contains(where: { $0.contains("1 task") && !$0.contains("1 tasks") }) {
                            return (false, "missing_1_task_\(Int(width))")
                        }
                    }

                    // 展开态校验：每个任务行卡片内的摘要/状态/恢复行与原位详情面板均可见且零重叠
                    if expandAll, let stack = ctrl.taskStackView {
                        var sawSummaryText = false
                        var sawDetailPanel = false
                        for groupBox in stack.arrangedSubviews {
                            guard let vStack = groupBox.subviews.first as? NSStackView else { continue }
                            for subCard in vStack.arrangedSubviews.dropFirst() {
                                if subCard.identifier?.rawValue.hasPrefix("history-") == true { continue }
                                let allTexts = collectSubviews(of: subCard, as: NSTextField.self)
                                if allTexts.contains(where: { $0.stringValue.contains("修复并发误投") }) {
                                    sawSummaryText = true
                                }
                                if subCard.subviews.contains(where: { collectSubviews(of: $0, as: NSView.self).contains { $0.identifier?.rawValue.hasPrefix("task-detail-panel:") == true } }) {
                                    sawDetailPanel = true
                                }
                                // 逐层检查每个直接容器内的同级 NSTextField 零重叠、非零尺寸
                                var byParent: [ObjectIdentifier: [NSTextField]] = [:]
                                for tf in allTexts where !tf.isHidden {
                                    guard let p = tf.superview else { continue }
                                    byParent[ObjectIdentifier(p), default: []].append(tf)
                                }
                                for (_, siblings) in byParent {
                                    let frames = siblings.map(\.frame)
                                    for i in 0..<frames.count {
                                        if frames[i].width <= 1 || frames[i].height <= 1 {
                                            return (false, "row_label_zero_\(lang.rawValue)_\(Int(width))")
                                        }
                                        for j in (i + 1)..<frames.count {
                                            let inter = frames[i].intersection(frames[j])
                                            if !inter.isNull && inter.width > 0.5 && inter.height > 0.5 {
                                                return (false, "row_overlap_\(lang.rawValue)_\(Int(width))")
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        if !sawSummaryText {
                            return (false, "expanded_missing_summary_\(lang.rawValue)_\(Int(width))")
                        }
                        if !sawDetailPanel {
                            return (false, "expanded_missing_detail_panel_\(lang.rawValue)_\(Int(width))")
                        }
                    }

                    // 首帧 680 中文离屏栅格化：断言所有可见会话组头图标（含 Codex）均有显著亮度像素，绝非空白
                    if !checkedColdIcons && lang == .zh && width == 680.0 && !expandAll, let stack = ctrl.taskStackView {
                        checkedColdIcons = true
                        let badges = collectSubviews(of: stack, as: AgentBadgeView.self)
                        if badges.count < 3 {
                            return (false, "missing_header_badges_\(badges.count)")
                        }
                        let bounds = root.bounds
                        guard let rep = root.bitmapImageRepForCachingDisplay(in: bounds) else {
                            return (false, "no_bitmap_rep")
                        }
                        root.cacheDisplay(in: bounds, to: rep)
                        let sx = CGFloat(rep.pixelsWide) / max(1, bounds.width)
                        let sy = CGFloat(rep.pixelsHigh) / max(1, bounds.height)
                        for (bIdx, badge) in badges.enumerated() {
                            let r = badge.convert(badge.bounds, to: root)
                            if r.maxY <= 0 || r.minY >= bounds.height { continue }
                            let x0 = max(0, Int(r.minX * sx))
                            let x1 = min(rep.pixelsWide - 1, Int(r.maxX * sx))
                            // NSBitmapImageRep colorAt(x, y) y=0 在顶部，root 坐标系原点在左下角
                            let yTop = max(0, Int((bounds.height - r.maxY) * sy))
                            let yBot = min(rep.pixelsHigh - 1, Int((bounds.height - r.minY) * sy))
                            guard x1 > x0 && yBot > yTop else { continue }
                            var maxLum = 0
                            for py in yTop...yBot {
                                for px in x0...x1 {
                                    if let c = rep.colorAt(x: px, y: py)?.usingColorSpace(.deviceRGB) {
                                        let lum = Int(max(c.redComponent, max(c.greenComponent, c.blueComponent)) * 255.0)
                                        if lum > maxLum { maxLum = lum }
                                    }
                                }
                            }
                            if maxLum < 90 {
                                return (false, "blank_icon_badge_\(bIdx)_peak_\(maxLum)")
                            }
                        }
                    }
                }
            }
        }
        return (true, "ok")
    }

    /// 离线自测：验证 0/1/多条活跃任务 × 刷新/语言切换下，侧栏「任务监控台」右侧与菜单栏均无活跃任务数字及占位，
    /// 同时完整保留任务监控台内统计、画布活跃任务动画数据与权限警示图标。
    static func selfTestNoActiveCountBadges() -> (Bool, String) {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.buildWindow()
        guard let win = ctrl.window, let root = win.contentView else {
            return (false, "window_missing")
        }
        let prevOverride = L10n.overrideLang
        defer { L10n.overrideLang = prevOverride }

        let nowTs = Int(Date().timeIntervalSince1970)
        func makeTasks(_ activeCount: Int) -> [DispatchTaskSummary] {
            var out: [DispatchTaskSummary] = []
            for i in 0..<activeCount {
                out.append(DispatchTaskSummary(
                    task: String(format: "aa11bb22cc33dd44ee55ff66000000%02x", i),
                    mode: "desktop", transport: "desktop_app",
                    callerAgent: "codex", callerSession: "c1", callerTitle: "Codex",
                    targetAgent: "agy", targetSession: "a1", sessionTitle: "AgentSynapse",
                    isArchived: false, synapseArchivedAt: nil,
                    status: i == 0 ? "working" : "watching", event: nil,
                    updatedAt: nowTs - i * 5, groupId: nil, wakeMode: "app", cwd: nil,
                    promptPreview: nil, workSummary: "活跃任务 \(i + 1)", workSummaryFull: "活跃任务 \(i + 1)",
                    resultFilePath: nil
                ))
            }
            out.append(DispatchTaskSummary(
                task: "ff99ee88dd77cc66bb55aa4400000001",
                mode: "desktop", transport: "desktop_app",
                callerAgent: "agy", callerSession: "a1", callerTitle: "AgentSynapse",
                targetAgent: "codex", targetSession: "c1", sessionTitle: "Codex",
                isArchived: false, synapseArchivedAt: nil,
                status: "done", event: "stop",
                updatedAt: nowTs - 120, groupId: nil, wakeMode: "app", cwd: nil,
                promptPreview: nil, workSummary: "已完成任务", workSummaryFull: "已完成任务",
                resultFilePath: nil
            ))
            return out
        }

        // 模拟菜单栏按钮配置（与 SynapseAppDelegate.applyStatusButtonAppearance 一致）
        let menuBarBtn = NSButton(frame: NSRect(x: 0, y: 0, width: 22, height: 22))
        menuBarBtn.title = " 3"
        SynapseAppDelegate.applyStatusButtonAppearance(menuBarBtn, permsReady: true)
        if !menuBarBtn.title.isEmpty || !menuBarBtn.attributedTitle.string.isEmpty || menuBarBtn.imagePosition != .imageOnly || menuBarBtn.image == nil {
            return (false, "menubar_ready_t=\(menuBarBtn.title)_at=\(menuBarBtn.attributedTitle.string)_pos=\(menuBarBtn.imagePosition.rawValue)_img=\(menuBarBtn.image != nil)")
        }
        menuBarBtn.title = " 9"
        SynapseAppDelegate.applyStatusButtonAppearance(menuBarBtn, permsReady: false)
        if !menuBarBtn.title.isEmpty || !menuBarBtn.attributedTitle.string.isEmpty || menuBarBtn.imagePosition != .imageOnly || menuBarBtn.image == nil {
            return (false, "menubar_unready_t=\(menuBarBtn.title)_at=\(menuBarBtn.attributedTitle.string)_pos=\(menuBarBtn.imagePosition.rawValue)_img=\(menuBarBtn.image != nil)")
        }

        for count in [0, 1, 3] {
            let tasks = makeTasks(count)
            let active = tasks.filter { !$0.isSynapseArchived && $0.isActive }
            for lang in [AppLang.zh, AppLang.en] {
                L10n.overrideLang = lang
                ctrl.selectTab(.tasks)
                ctrl.applyLocalization()
                ctrl.applyTasksRefresh(tasks: tasks, permsReady: false, force: true)
                root.layoutSubtreeIfNeeded()

                guard let tasksBtn = ctrl.navButtons[.tasks],
                      let permsBtn = ctrl.navButtons[.permissions] else {
                    return (false, "missing_nav_buttons")
                }
                let textFields = tasksBtn.subviews.compactMap { $0 as? NSTextField }
                let expectedTitle = L10n.t("任务监控台", "Task Monitor", lang: lang)
                if textFields.count != 1 || textFields[0].stringValue != expectedTitle {
                    return (false, "tasks_nav_extra_or_bad_label_\(count)_\(lang.rawValue)_\(textFields.map(\.stringValue))")
                }
                if tasksBtn.subviews.contains(where: { ($0 as? NSImageView) != nil && !$0.isHidden && $0.frame.minX > tasksBtn.bounds.midX }) {
                    return (false, "tasks_nav_unexpected_right_icon_\(count)")
                }
                // 权限页导航警示图标在缺权限时保持可见
                let permsWarnVisible = permsBtn.subviews.contains { ($0 as? NSImageView) != nil && !$0.isHidden && $0.frame.minX > permsBtn.bounds.midX }
                if !permsWarnVisible {
                    return (false, "perms_nav_warning_missing_\(count)_\(lang.rawValue)")
                }
                // 画布活跃任务动画输入保持完整
                if ctrl.synapseCanvas?.activeTasks.count != active.count {
                    return (false, "canvas_active_count_mismatch_\(count)")
                }
                // 监控台内部统计文案保持完整
                let summaryText = ctrl.taskSummaryLabel?.stringValue ?? ""
                if count > 0 {
                    let expectedActiveFrag = lang == .zh ? "运行中 \(count)" : "\(count) active"
                    if !summaryText.contains(expectedActiveFrag) {
                        return (false, "monitor_summary_missing_active_\(count)_\(lang.rawValue)_\(summaryText)")
                    }
                }
                // 权限就绪时权限警示图标自动隐藏，顶部状态条仍反映运行中任务
                ctrl.applyTasksRefresh(tasks: tasks, permsReady: true, force: true)
                root.layoutSubtreeIfNeeded()
                let permsWarnHiddenAfterReady = !permsBtn.subviews.contains { ($0 as? NSImageView) != nil && !$0.isHidden && $0.frame.minX > permsBtn.bounds.midX }
                if !permsWarnHiddenAfterReady {
                    return (false, "perms_nav_warning_not_hidden_when_ready")
                }
            }
        }
        return (true, "ok")
    }

    /// 使用隔离任务、真实 AppKit 按钮和重新加载的读标记验证完整链路。
    static func selfTestMonitorRead() -> (Bool, String) {
        NSApplication.shared.setActivationPolicy(.prohibited)
        let fm = FileManager.default
        let home = fm.temporaryDirectory.appendingPathComponent("monitor-read-\(UUID().uuidString)")
        let previous = getenv("SYNAPSE_HOME").map { String(cString: $0) }
        let lang = L10n.overrideLang
        defer {
            if let previous { setenv("SYNAPSE_HOME", previous, 1) } else { unsetenv("SYNAPSE_HOME") }
            L10n.overrideLang = lang
            try? fm.removeItem(at: home)
        }
        setenv("SYNAPSE_HOME", home.path, 1)
        L10n.overrideLang = .zh
        func descendants(_ v: NSView) -> [NSView] { [v] + v.subviews.flatMap(descendants) }
        do {
            var files: [URL: Data] = [:]
            func save(_ obj: [String: Any], _ relative: String) throws {
                let file = home.appendingPathComponent(relative)
                try fm.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
                let bytes = try JSONSerialization.data(withJSONObject: obj)
                try bytes.write(to: file)
                files[file] = bytes
            }
            let ids = (1...6).map { String(format: "%032x", $0) }
            var first: [String: Any] = [:]
            for (i, id) in ids.enumerated() {
                var obj: [String: Any] = ["task": id, "callerAgent": "codex", "targetAgent": "agy",
                    "targetSession": "test", "status": i == 2 ? "done" : "error",
                    "updatedAt": 300 - i, "title": "item-\(i)", "issue": "private-failure-A"]
                if i == 0 { first = obj }
                if i == 5 { obj["archivedAt"] = 400 }
                try save(obj, "dispatches/\(id)/task.json")
            }
            try save(["conversationId": "conv-check", "messages": [
                ["messageId": "linked", "taskId": ids[0], "status": "done"],
                ["messageId": "solo", "status": "error", "summary": "solo"]
            ]], "conversations/conv-check.json")
            let ctrl = MainConsoleWindowController()
            ctrl.disableExpandPersistence = true
            ctrl.groupExpandState = [:]
            ctrl.renderGroupModeOverride = "target"
            ctrl.buildWindow()
            ctrl.selectTab(.tasks)
            guard let stack = ctrl.taskStackView, let bulk = ctrl.markAllReadButton,
                  let search = ctrl.taskSearchField, let filter = ctrl.taskStatusFilterControl,
                  let scope = ctrl.taskScopeControl else { return (false, "missing_controls") }
            func reload() { ctrl.refreshTasksTab(tasks: DispatchTaskSummary.loadRecentFast(limit: 0)) }
            func rows() -> [MonitorReadButton] { descendants(stack).compactMap { $0 as? MonitorReadButton } }
            reload()
            let stateFile = home.appendingPathComponent("monitor-read.json")
            guard rows().count == 2, bulk.alerts.count == 4, !fm.fileExists(atPath: stateFile.path),
                  let row = rows().first else { return (false, "collapsed_scope") }
            row.performClick(nil)
            guard bulk.alerts.count == 3, rows().first?.markRead == false, ctrl.expandedDetailKey == nil,
                  !String(decoding: try Data(contentsOf: stateFile), as: UTF8.self).contains("private-failure")
            else { return (false, "single_click") }
            ctrl.monitorRead = MonitorReadState.load()
            ctrl.renderGroupModeOverride = "caller"
            ctrl.setTaskStatusFilter(.attention)
            guard rows().count == 3, filter.label(forSegment: 2) == "需关注 3" else { return (false, "reload_caller") }
            search.stringValue = "item-4"
            ctrl.handleTaskSearchChanged(search)
            guard bulk.alerts.count == 1, rows().count == 1 else { return (false, "search_scope") }
            bulk.performClick(nil)
            guard rows().isEmpty, !bulk.markRead, filter.label(forSegment: 2) == "需关注 2" else { return (false, "filtered") }
            bulk.performClick(nil)
            guard rows().count == 1, bulk.markRead else { return (false, "undo") }
            search.stringValue = ""
            ctrl.handleTaskSearchChanged(search)
            bulk.performClick(nil)
            guard rows().isEmpty, !bulk.markRead, bulk.alerts.count == 3 else { return (false, "all_read") }
            scope.selectedSegment = 1
            ctrl.handleTaskScopeChanged(scope)
            guard rows().count == 1, bulk.markRead else { return (false, "crossed_archive") }
            scope.selectedSegment = 0
            ctrl.handleTaskScopeChanged(scope)
            ctrl.renderGroupModeOverride = "conversation"
            ctrl.setTaskStatusFilter(.attention)
            guard rows().count == 1, bulk.alerts.first?.key == "msg:conv-check:solo" else { return (false, "linked") }
            bulk.performClick(nil)
            ctrl.setTaskStatusFilter(.all)
            guard let restore = rows().first(where: { $0.alerts.first?.key == "task:\(ids[0])" }),
                  !restore.markRead, !bulk.isEnabled else { return (false, "standalone") }
            restore.performClick(nil)
            guard bulk.alerts.count == 1, bulk.markRead else { return (false, "restore") }
            bulk.performClick(nil)
            guard files.allSatisfy({ (try? Data(contentsOf: $0.key)) == $0.value }),
                  ctrl.window?.isVisible == false else { return (false, "side_effect") }
            first["updatedAt"] = 500
            first["title"] = "new-title"
            try save(first, "dispatches/\(ids[0])/task.json")
            reload()
            guard !bulk.markRead else { return (false, "cosmetic_change") }
            first["issue"] = "private-failure-B"
            try save(first, "dispatches/\(ids[0])/task.json")
            reload()
            guard bulk.markRead, bulk.alerts.count == 1 else { return (false, "new_issue_same_second") }
            bulk.performClick(nil)
            first["lastInFlightAttemptId"] = "new-attempt"
            try save(first, "dispatches/\(ids[0])/task.json")
            reload()
            guard bulk.markRead, bulk.alerts.count == 1 else { return (false, "new_attempt") }
            return (true, "ok")
        } catch { return (false, "fixture_io:\(error)") }
    }

    /// R13 持续自动化交互回归：真实 AppKit 控件点击组头/键盘 Space、最近 3 条与查看更早/收起、轻量状态筛选、
    /// 关键词直达早期记录不刷屏、39+9 唯一会话去重计数、App/CLI/空会话/同名/混合归档隔离、按对话单侧归档与回复、
    /// 原位单开只读详情（长文/复制 ID/哈希失配拒显/缺失标注/迟到异步防串单/零副作用）及 680/820/920 布局自检。
    static func selfTestR13TaskMonitorInteractive() -> (Bool, String) {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        func allViews(in root: NSView) -> [NSView] {
            [root] + root.subviews.flatMap(allViews)
        }
        func allTexts(in root: NSView) -> [String] {
            var out: [String] = []
            for v in allViews(in: root) {
                if let tf = v as? NSTextField, !tf.isHidden {
                    out.append(tf.stringValue)
                } else if let tv = v as? NSTextView, !tv.isHidden {
                    out.append(tv.string)
                }
            }
            return out
        }
        func allButtons(in root: NSView) -> [NSButton] {
            allViews(in: root).compactMap { $0 as? NSButton }.filter { !$0.isHidden }
        }
        func allClickableRows(in root: NSView) -> [ClickableCardView] {
            allViews(in: root).compactMap { $0 as? ClickableCardView }.filter { !$0.isHidden }
        }
        func pump(_ seconds: TimeInterval = 0.08) {
            let deadline = Date().addingTimeInterval(seconds)
            while Date() < deadline {
                CFRunLoopRunInMode(.defaultMode, 0.01, false)
            }
        }
        func waitUntil(timeout: TimeInterval = 1.5, _ predicate: () -> Bool) -> Bool {
            let deadline = Date().addingTimeInterval(timeout)
            while Date() < deadline {
                if predicate() { return true }
                CFRunLoopRunInMode(.defaultMode, 0.01, false)
            }
            return predicate()
        }
        func sha256Hex(_ s: String) -> String {
            SHA256.hash(data: Data(s.utf8)).map { String(format: "%02x", $0) }.joined()
        }
        func dirHashes(_ root: URL) -> [String: String] {
            let fm = FileManager.default
            var res: [String: String] = [:]
            guard let en = fm.enumerator(at: root, includingPropertiesForKeys: [.isRegularFileKey]) else { return res }
            for case let url as URL in en {
                if url.lastPathComponent == "config.json" { continue }
                guard (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true,
                      let data = try? Data(contentsOf: url) else { continue }
                let rel = url.path.replacingOccurrences(of: root.path + "/", with: "")
                res[rel] = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            }
            return res
        }

        let envKeys = [
            "SYNAPSE_HOME", "SYNAPSE_DISABLE_LAUNCHCTL", "SYNAPSE_DISABLE_NOTIFICATIONS",
            "AGY_BRAIN_DIR", "CODEX_HOME", "ZCODE_DB_PATH", "SYNAPSE_CLI_BIN",
        ]
        var savedEnv: [String: String] = [:]
        for k in envKeys {
            if let raw = getenv(k) { savedEnv[k] = String(cString: raw) }
        }
        let savedLang = L10n.overrideLang

        let fm = FileManager.default
        let tmpRoot = fm.temporaryDirectory.appendingPathComponent("synapse-r13-selftest-\(UUID().uuidString)")
        let synHome = tmpRoot.appendingPathComponent(".agent-synapse")
        let dispDir = synHome.appendingPathComponent("dispatches")
        let convDir = synHome.appendingPathComponent("conversations")
        defer {
            for k in envKeys {
                if let val = savedEnv[k] { setenv(k, val, 1) } else { unsetenv(k) }
            }
            L10n.overrideLang = savedLang
            DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)
            try? fm.removeItem(at: tmpRoot)
        }

        do {
            try fm.createDirectory(at: dispDir, withIntermediateDirectories: true)
            try fm.createDirectory(at: convDir, withIntermediateDirectories: true)
        } catch {
            return (false, "mkdir_failed:\(error.localizedDescription)")
        }

        setenv("SYNAPSE_HOME", synHome.path, 1)
        setenv("SYNAPSE_DISABLE_LAUNCHCTL", "1", 1)
        setenv("SYNAPSE_DISABLE_NOTIFICATIONS", "1", 1)
        setenv("AGY_BRAIN_DIR", tmpRoot.appendingPathComponent("agy").path, 1)
        setenv("CODEX_HOME", tmpRoot.appendingPathComponent("codex").path, 1)
        setenv("ZCODE_DB_PATH", tmpRoot.appendingPathComponent("zdb").path, 1)
        setenv("SYNAPSE_CLI_BIN", "/usr/bin/false", 1)
        DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)

        let cfgURL = synHome.appendingPathComponent("config.json")
        guard let initCfgData = try? JSONSerialization.data(withJSONObject: ["taskGroupBy": "caller", "unrelated": "preserved"]),
              (try? initCfgData.write(to: cfgURL)) != nil else {
            return (false, "write_init_cfg_failed")
        }

        let now = Int(Date().timeIntervalSince1970)
        var no = 0
        var convMap: [String: [String: Any]] = [:]
        let longResultText = (1...18).map { "VERIFY_LONG_LINE_\($0): 详细核验结果正文行，包含边界检查、窄窗自动换行与无截断长文本内容。" }.joined(separator: "\n")
        let longResultSha = sha256Hex(longResultText)
        let tamperedSecret = "TAMPERED_UNVERIFIED_BODY_MUST_NEVER_APPEAR"

        for (archived, sizes) in [(false, [26, 8, 4, 1]), (true, [4, 2, 2, 1])] {
            for (k, size) in sizes.enumerated() {
                for _ in 0..<size {
                    let taskId = String(format: "f12dcbfe%024x", no)
                    let cid = String(format: "conv-%016x", no % 3)
                    let caller = "caller-same-name-prefix-\(k)"
                    let target = "target-same-prefix-\(no % 2)"
                    let summary = "TEST_TASK_\(no). demo"
                    let isWorking = (!archived && no == 0)
                    let isAttentionBuried = (!archived && no == 20)
                    let status: String = isWorking ? "working" : (isAttentionBuried ? "deferred_draft" : "done")
                    var r: [String: Any] = [
                        "task": taskId, "mode": "desktop", "transport": "desktop_app",
                        "callerAgent": "codex", "callerSession": caller,
                        "targetAgent": "agy", "targetSession": target,
                        "status": status,
                        "event": isWorking ? "working" : (isAttentionBuried ? "deferred" : "stop"),
                        "deliveryState": isWorking ? "delivered_verified" : (isAttentionBuried ? "deferred" : "returned_inline"),
                        "receiptVerified": isWorking,
                        "inlineReturned": false,
                        "updatedAt": now - 20 * no, "createdAt": now - 20 * no - 10,
                        "title": summary, "summary": summary, "summaryFull": summary,
                        "prompt": "真实指令正文 #\(no)：执行任务 \(summary)",
                        "conversationId": cid, "wakeMode": "app",
                    ]
                    if isAttentionBuried { r["error"] = "输入框存在未发送草稿，已安全退避" }
                    if archived { r["archivedAt"] = now - 5 }
                    let tDir = dispDir.appendingPathComponent(taskId)
                    try? fm.createDirectory(at: tDir, withIntermediateDirectories: true)
                    if no == 0 {
                        r["resultSha256"] = longResultSha
                        try? longResultText.write(to: tDir.appendingPathComponent("result.txt"), atomically: true, encoding: .utf8)
                    } else if no == 1 {
                        r["resultSha256"] = sha256Hex("expected_clean_result")
                        try? tamperedSecret.write(to: tDir.appendingPathComponent("result.txt"), atomically: true, encoding: .utf8)
                    } else if no == 2 {
                        r["resultSha256"] = sha256Hex("missing_file_expected")
                    }
                    if let d = try? JSONSerialization.data(withJSONObject: r) {
                        try? d.write(to: tDir.appendingPathComponent("task.json"))
                    }
                    let msg: [String: Any] = [
                        "messageId": String(format: "msg-%016x", no),
                        "conversationId": cid, "kind": "task_dispatch",
                        "fromAgent": "codex", "fromSession": caller,
                        "toAgent": "agy", "toSession": target,
                        "taskId": taskId, "status": status,
                        "deliveryState": isWorking ? "delivered_verified" : "returned_inline",
                        "receiptVerified": isWorking,
                        "createdAt": now - 20 * no - 10, "updatedAt": now - 20 * no,
                        "summary": summary, "summaryFull": summary,
                    ]
                    var c = convMap[cid] ?? [
                        "conversationId": cid, "createdAt": now - 1000, "updatedAt": now - no,
                        "topic": "same-topic",
                        "participants": [["agent": "codex", "session": caller], ["agent": "agy", "session": target]],
                        "messages": [[String: Any]](),
                    ]
                    var msgs = (c["messages"] as? [[String: Any]]) ?? []
                    msgs.append(msg)
                    c["messages"] = msgs
                    convMap[cid] = c
                    no += 1
                }
            }
        }
        for (cid, obj) in convMap {
            if let d = try? JSONSerialization.data(withJSONObject: obj) {
                try? d.write(to: convDir.appendingPathComponent("\(cid).json"))
            }
        }

        let hashesBeforeBrowse = dirHashes(synHome)
        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.groupExpandState = [:]
        var jumpCalls: [(String, String)] = []
        var copiedIds: [String] = []
        ctrl.jumpHandlerOverrideForTesting = { kind, task in jumpCalls.append((kind, task.task)) }
        ctrl.copyTaskIdHandlerForTesting = { id in copiedIds.append(id) }
        ctrl.buildWindow()
        guard let win = ctrl.window, let root = win.contentView,
              let seg = ctrl.taskScopeControl, let pop = ctrl.taskGroupPopup,
              let search = ctrl.taskSearchField, let stack = ctrl.taskStackView,
              let filterSeg = ctrl.taskStatusFilterControl else {
            return (false, "missing_controls")
        }
        if win.isVisible { return (false, "window_visible_initial") }
        win.setContentSize(NSSize(width: 820, height: 740))
        L10n.overrideLang = .zh

        let all = DispatchTaskSummary.loadRecentFast(limit: 200)
        if all.count != 48 { return (false, "expected_48_got_\(all.count)") }
        ctrl.selectTab(.tasks)
        ctrl.applyLocalization()
        ctrl.recentTasksCache = all
        ctrl.recentConversationsCache = ConversationRecord.loadAll(limit: 100)
        ctrl.refreshTasksTab(tasks: all, force: true)
        root.layoutSubtreeIfNeeded()

        if pop.itemTitles != ["按目标会话", "按源会话", "按对话"] { return (false, "bad_choices_\(pop.itemTitles)") }
        if seg.label(forSegment: 0) != "未归档 (4)" || seg.label(forSegment: 1) != "已归档 (4)" {
            return (false, "bad_caller_counts_\(seg.label(forSegment: 0) ?? "")_\(seg.label(forSegment: 1) ?? "")")
        }
        let sum0 = ctrl.taskSummaryLabel?.stringValue ?? ""
        if !sum0.contains("4 个会话") || !sum0.contains("39 条任务") { return (false, "bad_summary_\(sum0)") }
        if stack.arrangedSubviews.count != 4 { return (false, "expected_4_groups_\(stack.arrangedSubviews.count)") }

        let headerTitles = allClickableRows(in: stack)
            .filter { $0.identifier?.rawValue.hasPrefix("group-header:") == true }
            .compactMap { $0.subviews.compactMap({ $0 as? NSTextField }).first(where: { $0.stringValue.contains("Codex") })?.stringValue }
        if Set(headerTitles).count != 4 { return (false, "disambiguation_failed_\(headerTitles)") }
        if allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 3 {
            return (false, "initial_recent_3_failed")
        }

        // 旧配置 status/flat 无副作用回退到 target
        for legacy in ["status", "flat"] {
            guard let rawBytes = try? JSONSerialization.data(withJSONObject: ["taskGroupBy": legacy, "unrelated": "keep"], options: [.sortedKeys]) else {
                return (false, "encode_legacy_failed")
            }
            try? rawBytes.write(to: cfgURL)
            ctrl.applyLocalization()
            ctrl.refreshTasksTab(tasks: all, force: true)
            let afterBytes = try? Data(contentsOf: cfgURL)
            if afterBytes != rawBytes || SynapseConfigStore.taskGroupBy() != "target" || pop.indexOfSelectedItem != 0 {
                return (false, "legacy_fallback_failed_\(legacy)")
            }
            if seg.label(forSegment: 0) != "未归档 (2)" || seg.label(forSegment: 1) != "已归档 (2)" {
                return (false, "target_counts_failed")
            }
        }

        // 切对话分组并校验 config.json 保留 unrelated + 单侧归档隔离 + 原位详情 + 回复按钮
        pop.selectItem(at: 2)
        ctrl.handleTaskGroupChanged(pop)
        if let saved = (try? Data(contentsOf: cfgURL)).flatMap({ try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) {
            if (saved["taskGroupBy"] as? String) != "conversation" || (saved["unrelated"] as? String) != "keep" {
                return (false, "conversation_persist_failed")
            }
        } else {
            return (false, "read_saved_cfg_failed")
        }
        if seg.label(forSegment: 0) != "未归档 (3)" || seg.label(forSegment: 1) != "已归档 (3)" {
            return (false, "conv_counts_failed")
        }
        let convSum = ctrl.taskSummaryLabel?.stringValue ?? ""
        if !convSum.contains("3 个对话") || !convSum.contains("39 条消息") { return (false, "conv_sum_failed_\(convSum)") }
        let convRows = allClickableRows(in: stack).filter { $0.identifier?.rawValue.hasPrefix("conv-msg-row:") == true }
        if convRows.count != 3 || !allButtons(in: stack).contains(where: { $0.title == "回复" }) {
            return (false, "conv_rows_or_reply_failed")
        }
        convRows[0].triggerClick()
        pump(0.1)
        if allViews(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-detail-panel:") == true }).count != 1 {
            return (false, "conv_detail_open_failed")
        }
        convRows[0].triggerClick()
        seg.selectedSegment = 1
        ctrl.handleTaskScopeChanged(seg)
        let convArchSum = ctrl.taskSummaryLabel?.stringValue ?? ""
        if !convArchSum.contains("3 个对话") || !convArchSum.contains("9 条消息") { return (false, "conv_arch_sum_failed_\(convArchSum)") }
        seg.selectedSegment = 0
        ctrl.handleTaskScopeChanged(seg)

        // 切回按源会话：点击组头、Space 折叠、展开更早 23 条并刷新保留、收起较早记录
        pop.selectItem(at: 1)
        ctrl.handleTaskGroupChanged(pop)
        root.layoutSubtreeIfNeeded()
        let hdrs = allClickableRows(in: stack).filter { $0.identifier?.rawValue.hasPrefix("group-header:") == true }
        if hdrs.count != 4 { return (false, "caller_hdrs_not_4") }
        hdrs[1].triggerClick()
        root.layoutSubtreeIfNeeded()
        if allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 6 {
            return (false, "expand_g1_not_6")
        }
        let hdrs2 = allClickableRows(in: stack).filter { $0.identifier?.rawValue.hasPrefix("group-header:") == true }
        if let spaceEvt = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: win.windowNumber, context: nil, characters: " ", charactersIgnoringModifiers: " ", isARepeat: false, keyCode: 49) {
            hdrs2[1].keyDown(with: spaceEvt)
        }
        root.layoutSubtreeIfNeeded()
        if allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 3 {
            return (false, "space_collapse_g1_failed")
        }
        guard let moreBtn = allButtons(in: stack).first(where: { $0.identifier?.rawValue.hasPrefix("history-more:") == true }) else {
            return (false, "missing_more_btn")
        }
        moreBtn.performClick(nil)
        root.layoutSubtreeIfNeeded()
        if allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 26 {
            return (false, "expand_all_26_failed")
        }
        ctrl.refreshTasksTab(tasks: all, force: true)
        root.layoutSubtreeIfNeeded()
        if allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 26 {
            return (false, "refresh_lost_history_expand")
        }
        guard let collapseBtn = allButtons(in: stack).first(where: { $0.identifier?.rawValue.hasPrefix("history-collapse:") == true }) else {
            return (false, "missing_collapse_btn")
        }
        collapseBtn.performClick(nil)
        root.layoutSubtreeIfNeeded()
        if allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 3 {
            return (false, "collapse_back_to_3_failed")
        }

        // 轻量状态筛选（捞出第 20 条需关注任务）+ 关键词搜索（直达第 25 条不刷屏）
        filterSeg.selectedSegment = 2
        ctrl.handleTaskStatusFilterChanged(filterSeg)
        root.layoutSubtreeIfNeeded()
        if seg.label(forSegment: 0) != "未归档 (4)" || !allTexts(in: stack).contains(where: { $0.contains("TEST_TASK_20. demo") }) {
            return (false, "attention_filter_failed")
        }
        filterSeg.selectedSegment = 0
        ctrl.handleTaskStatusFilterChanged(filterSeg)
        search.stringValue = "TEST_TASK_25."
        ctrl.handleTaskSearchChanged(search)
        root.layoutSubtreeIfNeeded()
        if seg.label(forSegment: 0) != "未归档 (4)" || stack.arrangedSubviews.count != 1
            || allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true }).count != 1
            || !allTexts(in: stack).contains(where: { $0.contains("TEST_TASK_25. demo") }) {
            return (false, "search_early_25_failed")
        }
        search.stringValue = ""
        ctrl.handleTaskSearchChanged(search)
        root.layoutSubtreeIfNeeded()

        // 原位详情单开 + 长文核验 + 复制 ID + 刷新保留 + 哈希失配拦截 + 缺失标注 + 迟到异步防串单 + 全程零副作用
        let detailRows0 = allClickableRows(in: stack).filter { $0.identifier?.rawValue.hasPrefix("task-row:") == true }
        detailRows0[0].triggerClick()
        let okLong = waitUntil(timeout: 1.5) { allTexts(in: stack).contains { $0.contains("VERIFY_LONG_LINE_18") } }
        if !okLong { return (false, "long_detail_not_loaded") }
        guard let copyBtn = allButtons(in: stack).first(where: { $0.identifier?.rawValue.hasPrefix("copy-task-id:") == true }) else {
            return (false, "missing_copy_btn")
        }
        copyBtn.performClick(nil)
        if copiedIds.last != String(format: "f12dcbfe%024x", 0) { return (false, "copy_id_failed") }
        ctrl.refreshTasksTab(tasks: all, force: true)
        root.layoutSubtreeIfNeeded()
        if allViews(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-detail-panel:") == true }).count != 1 {
            return (false, "refresh_closed_detail")
        }
        allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true })[1].triggerClick()
        _ = waitUntil(timeout: 1.5) { allTexts(in: stack).contains { $0.contains("哈希") || $0.contains("Hash") } }
        let t1Texts = allTexts(in: stack)
        if allViews(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-detail-panel:") == true }).count != 1
            || t1Texts.contains(where: { $0.contains(tamperedSecret) })
            || !t1Texts.contains(where: { $0.contains("哈希") || $0.contains("Hash") }) {
            return (false, "hash_mismatch_guard_failed")
        }
        allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true })[2].triggerClick()
        let okMiss = waitUntil(timeout: 1.5) { allTexts(in: stack).contains { $0.contains("缺失") || $0.contains("Missing") } }
        if !okMiss { return (false, "missing_marker_failed") }

        var pendingCbs: [(String, UInt64, (DispatchTaskDetail) -> Void)] = []
        ctrl.detailLoaderOverrideForTesting = { k, tok, cb in pendingCbs.append((k, tok, cb)) }
        allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true })[0].triggerClick()
        allClickableRows(in: stack).filter({ $0.identifier?.rawValue.hasPrefix("task-row:") == true })[1].triggerClick()
        if pendingCbs.count != 2 { return (false, "expected_2_pending_loads") }
        let freshB = DispatchTaskDetail(
            taskId: String(format: "f12dcbfe%024x", 1), requestToken: pendingCbs[1].1, isConversationMessageOnly: false,
            mode: "desktop", transport: "desktop_app", callerAgent: "codex", callerSession: "c", targetAgent: "agy", targetSession: "t",
            conversationId: nil, messageId: nil, replyToMessageId: nil,
            instructionText: "FRESH_B", instructionSource: "prompt", executionStatus: "done", executionEvent: "stop",
            deliveryState: "delivered_verified", wakeChannel: "app", receiptVerified: true, receiptDetail: nil,
            resultText: "FRESH_RESULT_B_ONLY", resultVerification: .verified, verificationNote: nil, errorReason: nil,
            createdAt: now - 10, updatedAt: now, archivedAt: nil, canPreciseJumpToTask: false
        )
        let staleA = DispatchTaskDetail(
            taskId: String(format: "f12dcbfe%024x", 0), requestToken: pendingCbs[0].1, isConversationMessageOnly: false,
            mode: "desktop", transport: "desktop_app", callerAgent: "codex", callerSession: "c", targetAgent: "agy", targetSession: "t",
            conversationId: nil, messageId: nil, replyToMessageId: nil,
            instructionText: "STALE_A", instructionSource: "prompt", executionStatus: "done", executionEvent: "stop",
            deliveryState: "delivered_verified", wakeChannel: "app", receiptVerified: true, receiptDetail: nil,
            resultText: "STALE_RESULT_A_DROPPED", resultVerification: .verified, verificationNote: nil, errorReason: nil,
            createdAt: now - 10, updatedAt: now, archivedAt: nil, canPreciseJumpToTask: false
        )
        pendingCbs[1].2(freshB)
        pump(0.04)
        pendingCbs[0].2(staleA)
        pump(0.04)
        let raceTexts = allTexts(in: stack)
        if !raceTexts.contains(where: { $0.contains("FRESH_RESULT_B_ONLY") }) || raceTexts.contains(where: { $0.contains("STALE_RESULT_A_DROPPED") }) {
            return (false, "late_callback_bleed")
        }
        ctrl.detailLoaderOverrideForTesting = nil
        if !jumpCalls.isEmpty || dirHashes(synHome) != hashesBeforeBrowse || win.isVisible {
            return (false, "side_effect_detected")
        }

        // App vs CLI + 空会话单次目标 + 混合归档定向归档/恢复零越权
        let extraIds = [
            ("11111111111111111111111111111101", "desktop", "desktop_app", "shared-sess-id", "Shared Title"),
            ("11111111111111111111111111111102", "protocol", "cli", "shared-sess-id", "Shared Title"),
            ("11111111111111111111111111111103", "protocol", "cli", "", "One-shot CLI A"),
            ("11111111111111111111111111111104", "protocol", "cli", "", "One-shot CLI B"),
        ]
        for (tid, mode, tr, sid, sum) in extraIds {
            let td = dispDir.appendingPathComponent(tid)
            try? fm.createDirectory(at: td, withIntermediateDirectories: true)
            let rec: [String: Any] = [
                "task": tid, "mode": mode, "transport": tr,
                "callerAgent": "codex", "callerSession": "extra-caller",
                "targetAgent": "agy", "targetSession": sid,
                "status": "done", "event": "stop",
                "updatedAt": now + 100, "createdAt": now + 90,
                "title": sum, "summary": sum, "summaryFull": sum,
            ]
            if let d = try? JSONSerialization.data(withJSONObject: rec) {
                try? d.write(to: td.appendingPathComponent("task.json"))
            }
        }
        let allExtra = DispatchTaskSummary.loadRecentFast(limit: 200)
        pop.selectItem(at: 0)
        ctrl.handleTaskGroupChanged(pop)
        ctrl.refreshTasksTab(tasks: allExtra, force: true)
        root.layoutSubtreeIfNeeded()
        if seg.label(forSegment: 0) != "未归档 (6)" { return (false, "app_cli_isolation_count_failed") }
        guard let cliArchBtn = allButtons(in: stack).first(where: { $0.identifier?.rawValue == "group-archive:cli:agy:shared-sess-id" }) else {
            return (false, "missing_cli_arch_btn")
        }
        cliArchBtn.performClick(nil)
        root.layoutSubtreeIfNeeded()
        if seg.label(forSegment: 0) != "未归档 (5)" || seg.label(forSegment: 1) != "已归档 (3)" {
            return (false, "cli_arch_scope_mismatch")
        }
        if ctrl.recentTasksCache.first(where: { $0.task == "11111111111111111111111111111101" })?.isSynapseArchived != false
            || ctrl.recentTasksCache.first(where: { $0.task == "11111111111111111111111111111102" })?.isSynapseArchived != true {
            return (false, "cli_arch_leaked_to_desktop")
        }
        seg.selectedSegment = 1
        ctrl.handleTaskScopeChanged(seg)
        root.layoutSubtreeIfNeeded()
        guard let cliRestoreBtn = allButtons(in: stack).first(where: { $0.identifier?.rawValue == "group-archive:cli:agy:shared-sess-id" }) else {
            return (false, "missing_cli_restore_btn")
        }
        cliRestoreBtn.performClick(nil)
        root.layoutSubtreeIfNeeded()
        if seg.label(forSegment: 0) != "未归档 (6)" || seg.label(forSegment: 1) != "已归档 (2)" {
            return (false, "cli_restore_failed")
        }

        // 混合归档状态测试：对同时存在未归档(1活跃+25完成)和已归档(4条)的 caller-0 执行归档，仅归档 25 条非活跃未归档任务，活跃项与已归档侧不受越权破坏
        seg.selectedSegment = 0
        ctrl.handleTaskScopeChanged(seg)
        pop.selectItem(at: 1)
        ctrl.handleTaskGroupChanged(pop)
        root.layoutSubtreeIfNeeded()
        let movedMix = SynapseConfigStore.setGroupArchived(groupKey: "caller:codex:caller-same-name-prefix-0", groupMode: "caller", archived: true, scopeArchived: false)
        if movedMix != 25 { return (false, "mixed_archive_expected_25_got_\(movedMix)") }
        let afterMix = DispatchTaskSummary.loadRecentFast(limit: 200)
        let activeStillOpen = afterMix.first(where: { $0.task == String(format: "f12dcbfe%024x", 0) })?.isSynapseArchived == false
        if !activeStillOpen { return (false, "mixed_archive_touched_active_task") }

        let layout = MainConsoleWindowController.verifyTasksLayoutNoOverlap()
        if !layout.ok { return (false, "layout_failed:\(layout.detail)") }
        return (true, "ok")
    }

    /// R14 持续自动化交互回归：宿主桥接默认折叠/整行点击与键盘 Space 切换/按钮不误触折叠/8 宿主热度平铺网格/
    /// 状态与路由禁用及未安装区分/单格失败重试与精确确认（含历史旧 MCP 默认取消与仅显键名）/防重入与过期慢回读/
    /// 监控台刷新与语言切换保态/真实隔离 HOME 单格桥接与取消桥接/680-820-920 几何零重叠，
    /// 以及 205 条任务（>200）与 105 个对话（>100）无上限快读、去重计数与最早期历史搜索验证。
    static func selfTestR14HostBridgeAndUnboundedMonitor() -> (Bool, String) {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        func pumpMainRunLoop(until condition: () -> Bool, timeout: TimeInterval = 5.0) -> Bool {
            let deadline = Date().addingTimeInterval(timeout)
            while Date() < deadline {
                if condition() { return true }
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.015))
            }
            return condition()
        }
        func collectAllViews(in root: NSView) -> [NSView] {
            var out: [NSView] = [root]
            for sub in root.subviews { out.append(contentsOf: collectAllViews(in: sub)) }
            return out
        }
        func findButton(in root: NSView, id: String) -> NSButton? {
            collectAllViews(in: root).compactMap { $0 as? NSButton }.first { $0.identifier?.rawValue == id }
        }
        func findView(in root: NSView, id: String) -> NSView? {
            collectAllViews(in: root).first { $0.identifier?.rawValue == id }
        }
        func sendMouseClick(to view: NSView, in win: NSWindow, at pointInView: NSPoint) {
            let ptInWin = view.convert(pointInView, to: nil)
            guard let ev = NSEvent.mouseEvent(
                with: .leftMouseDown, location: ptInWin, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: win.windowNumber,
                context: nil, eventNumber: 1, clickCount: 1, pressure: 1.0
            ) else { return }
            view.mouseDown(with: ev)
        }
        func sendKeyDown(to view: NSView, in win: NSWindow, keyCode: UInt16, chars: String) {
            guard let ev = NSEvent.keyEvent(
                with: .keyDown, location: .zero, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: win.windowNumber,
                context: nil, characters: chars, charactersIgnoringModifiers: chars,
                isARepeat: false, keyCode: keyCode
            ) else { return }
            view.keyDown(with: ev)
        }

        let prevLang = L10n.overrideLang
        defer { L10n.overrideLang = prevLang }

        func makeCtrl() -> (MainConsoleWindowController, NSWindow, NSView) {
            let ctrl = MainConsoleWindowController()
            ctrl.disableExpandPersistence = true
            ctrl.buildWindow()
            let win = ctrl.window!
            let root = win.contentView!
            win.setContentSize(NSSize(width: 820, height: 820))
            L10n.overrideLang = .zh
            ctrl.selectTab(.permissions)
            ctrl.applyLocalization()
            root.layoutSubtreeIfNeeded()
            return (ctrl, win, root)
        }

        // 1) 默认折叠 + 精简仅 MCP 标题与已接入 x/8 + 整行点击/键盘切换 + 按钮绝不触发展开/收起
        do {
            let (ctrl, win, root) = makeCtrl()
            let mixed = makeDemoHostBridgeSnapshotMixedStates()
            let allDone = makeDemoHostBridgeSnapshotAllConnected()
            var batchCalls = 0
            ctrl.bridgeActionRunnerForTesting = { action, hostId, _ in
                if action == "apply_all" { batchCalls += 1 }
                return HostBridgeActionResult(
                    ok: true, action: action, hostId: hostId, reloadRequired: true, changed: true,
                    refusedReason: nil, messageZh: "已完成 MCP 桥接", messageEn: "MCP bridged",
                    refreshedSnapshot: action == "apply_all" ? allDone : mixed
                )
            }
            ctrl.setHostBridgeSnapshotForRender(mixed, expanded: nil)
            root.layoutSubtreeIfNeeded()
            if win.isVisible || ctrl.isHostBridgeExpandedForTesting || ctrl.hostBridgeDrawer?.superview != nil || ctrl.hostBridgeChevronLabel?.stringValue != "▸" {
                return (false, "bridge_default_collapsed_failed")
            }
            let subText = ctrl.hostIntSubLabel?.stringValue ?? ""
            if !subText.contains("已接入 6/8") || !subText.contains("冲突 1") || subText.contains("部分接入") || subText.contains("Antigravity") {
                return (false, "bridge_concise_summary_failed:\(subText)")
            }
            guard let header = ctrl.hostBridgeHeaderRow, let titleLbl = ctrl.hostIntTitleLabel, let connectAllBtn = ctrl.hostIntButton else {
                return (false, "bridge_missing_header_controls")
            }
            connectAllBtn.performClick(nil)
            if !pumpMainRunLoop(until: { batchCalls == 1 && !ctrl.isBatchBridging }) || ctrl.isHostBridgeExpandedForTesting {
                return (false, "bridge_connect_all_toggled_collapse")
            }
            let titlePt = titleLbl.convert(NSPoint(x: titleLbl.bounds.midX, y: titleLbl.bounds.midY), to: header)
            sendMouseClick(to: header, in: win, at: titlePt)
            root.layoutSubtreeIfNeeded()
            if !ctrl.isHostBridgeExpandedForTesting || ctrl.hostBridgeChevronLabel?.stringValue != "▾" {
                return (false, "bridge_header_click_expand_failed")
            }
            sendKeyDown(to: header, in: win, keyCode: 49, chars: " ")
            root.layoutSubtreeIfNeeded()
            if ctrl.isHostBridgeExpandedForTesting { return (false, "bridge_space_collapse_failed") }
            sendKeyDown(to: header, in: win, keyCode: 36, chars: "\r")
            root.layoutSubtreeIfNeeded()
            if !ctrl.isHostBridgeExpandedForTesting { return (false, "bridge_enter_expand_failed") }
        }

        // 2) 4 家本机部分子集与 8 家全安装对照的社区热度顺序（680/820/920 2 列 + 1220 4 列）与路由视图顺序独立 + 0/1/部分/8 状态与边界保护
        do {
            let (ctrl, win, root) = makeCtrl()
            let emptySnap = makeDemoHostBridgeSnapshotEmpty()
            let singleSnap = makeDemoHostBridgeSnapshotSingle()
            let subsetSnap = makeDemoHostBridgeSnapshotLocalSubset()
            let mixed = makeDemoHostBridgeSnapshotMixedStates()
            let wantOrder = ["claude", "codex", "cursor", "agy", "opencode", "windsurf", "gemini", "zcode"]
            if SynapseConfigStore.hostBridgePopularityOrder != wantOrder {
                return (false, "popularity_order_mismatch")
            }

            // 0 宿主空态：清晰空态 + 0/0 + 禁批量 + 零占位格
            ctrl.setHostBridgeSnapshotForRender(emptySnap, expanded: true)
            root.layoutSubtreeIfNeeded()
            if findView(in: root, id: "host-bridge-empty-state") == nil
                || ctrl.hostIntButton?.isEnabled != false
                || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("0/0") {
                return (false, "zero_host_empty_state_or_disable_batch_failed")
            }
            let zeroTiles = collectAllViews(in: ctrl.hostBridgeGridContainer!).filter {
                $0.identifier?.rawValue.hasPrefix("host-bridge-tile:") == true
            }
            if !zeroTiles.isEmpty { return (false, "zero_host_rendered_placeholders") }

            // 1 宿主：分母 0/1 + 单格无占位 + 启用批量 + 按钮严格为「桥接」
            ctrl.setHostBridgeSnapshotForRender(singleSnap, expanded: true)
            root.layoutSubtreeIfNeeded()
            if ctrl.hostIntButton?.isEnabled != true
                || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 0/1")
                || findButton(in: root, id: "host-bridge-apply:claude")?.title != "桥接" {
                return (false, "single_host_summary_or_batch_failed")
            }
            let oneTiles = collectAllViews(in: ctrl.hostBridgeGridContainer!).filter {
                $0.identifier?.rawValue.hasPrefix("host-bridge-tile:") == true
            }
            if oneTiles.count != 1 || oneTiles[0].identifier?.rawValue != "host-bridge-tile:claude" {
                return (false, "single_host_tile_mismatch")
            }

            // 4 家部分子集：严格保持热度相对顺序 claude,codex,agy,opencode 且分母为 3/4（含外部接入保护）
            ctrl.setHostBridgeSnapshotForRender(subsetSnap, expanded: true)
            root.layoutSubtreeIfNeeded()
            if !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 3/4") {
                return (false, "subset_denominator_wrong:\(ctrl.hostIntSubLabel?.stringValue ?? "")")
            }
            do {
                guard let grid = ctrl.hostBridgeGridContainer, let doc = ctrl.permDocView else {
                    return (false, "missing_subset_grid")
                }
                let tiles = collectAllViews(in: grid).filter { $0.identifier?.rawValue.hasPrefix("host-bridge-tile:") == true }
                let mapped: [(String, NSRect)] = tiles.map { t in
                    let id = String((t.identifier?.rawValue ?? "").dropFirst("host-bridge-tile:".count))
                    return (id, t.convert(t.bounds, to: doc))
                }
                let ordered = mapped.sorted { a, b in
                    if abs(a.1.minY - b.1.minY) > 4 { return a.1.minY < b.1.minY }
                    return a.1.minX < b.1.minX
                }
                if ordered.map({ $0.0 }) != ["claude", "codex", "agy", "opencode"] {
                    return (false, "subset_relative_order_wrong:\(ordered.map { $0.0 })")
                }
            }

            // 8 家全安装对照：2 列与 4 列均按完整热度顺序排布，路由顺序不受影响，状态/外部/冲突/路由禁用严格分离
            for w in [680.0, 920.0, 1220.0] {
                win.setContentSize(NSSize(width: w, height: 820))
                ctrl.setHostBridgeSnapshotForRender(mixed, expanded: true)
                root.layoutSubtreeIfNeeded()
                guard let grid = ctrl.hostBridgeGridContainer, let doc = ctrl.permDocView else {
                    return (false, "missing_bridge_grid")
                }
                let tiles = collectAllViews(in: grid).filter { $0.identifier?.rawValue.hasPrefix("host-bridge-tile:") == true }
                let mapped: [(String, NSRect)] = tiles.map { t in
                    let id = String((t.identifier?.rawValue ?? "").dropFirst("host-bridge-tile:".count))
                    return (id, t.convert(t.bounds, to: doc))
                }
                let ordered = mapped.sorted { a, b in
                    if abs(a.1.minY - b.1.minY) > 4 { return a.1.minY < b.1.minY }
                    return a.1.minX < b.1.minX
                }
                if ordered.map({ $0.0 }) != wantOrder { return (false, "tile_visual_order_wrong_\(Int(w))") }
                let rows = Set(ordered.map { Int(round($0.1.minY / 10.0)) }).count
                if rows != (w >= 1200 ? 2 : 4) { return (false, "tile_rows_wrong_\(Int(w))_\(rows)") }
            }
            if SynapseConfigStore.agents.map(\.id) != ["agy", "codex", "zcode", "claude", "opencode", "gemini", "cursor", "windsurf"] {
                return (false, "routing_order_mutated")
            }
            if findButton(in: root, id: "host-bridge-apply:windsurf")?.isEnabled != true
                || findButton(in: root, id: "host-bridge-apply:windsurf")?.title != "桥接"
                || findButton(in: root, id: "host-bridge-remove:codex")?.title != "取消桥接"
                || findView(in: root, id: "host-bridge-tag-disabled:gemini") == nil
                || findButton(in: root, id: "host-bridge-remove:gemini")?.isEnabled != true
                || findButton(in: root, id: "host-bridge-remove:gemini")?.title != "取消桥接"
                || findButton(in: root, id: "host-bridge-protected:cursor")?.isEnabled != false
                || findButton(in: root, id: "host-bridge-protected:opencode")?.isEnabled != false
                || findButton(in: root, id: "host-bridge-conflict:zcode")?.isEnabled != false {
                return (false, "status_tags_or_disable_state_wrong")
            }
        }

        // 3) 失败重试 + 拒绝预览不谎报成功 + 历史旧 MCP 二次确认（默认取消/仅键名/无旧术语）+ 防重入 + 慢回读丢弃 + 监控台刷新保态
        do {
            let (ctrl, _, root) = makeCtrl()
            let mixed = makeDemoHostBridgeSnapshotMixedStates()
            let allDone = makeDemoHostBridgeSnapshotAllConnected()
            ctrl.setHostBridgeSnapshotForRender(mixed, expanded: true)
            root.layoutSubtreeIfNeeded()

            var tries = 0
            ctrl.bridgeActionRunnerForTesting = { action, hostId, _ in
                if action == "apply" && hostId == "windsurf" {
                    tries += 1
                    if tries == 1 {
                        return HostBridgeActionResult(ok: false, action: "apply", hostId: "windsurf", reloadRequired: false, changed: false, refusedReason: "write_failed:io", messageZh: "写入失败，原配置未改动", messageEn: "Write failed", refreshedSnapshot: mixed)
                    }
                    return HostBridgeActionResult(ok: true, action: "apply", hostId: "windsurf", reloadRequired: true, changed: true, refusedReason: nil, messageZh: "已写入 Synapse MCP 配置", messageEn: "MCP configured", refreshedSnapshot: allDone)
                }
                return HostBridgeActionResult(ok: true, action: action, hostId: hostId, reloadRequired: true, changed: true, refusedReason: nil, messageZh: "ok", messageEn: "ok", refreshedSnapshot: mixed)
            }
            findButton(in: root, id: "host-bridge-apply:windsurf")?.performClick(nil)
            if !pumpMainRunLoop(until: { tries == 1 && ctrl.inFlightBridgeHosts.isEmpty }) || !ctrl.currentHostBridgeFeedbackForTesting.contains("写入失败") {
                return (false, "bridge_failure_feedback_failed")
            }
            findButton(in: root, id: "host-bridge-apply:windsurf")?.performClick(nil)
            if !pumpMainRunLoop(until: { tries == 2 && ctrl.inFlightBridgeHosts.isEmpty }) || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 8/8") {
                return (false, "bridge_retry_recovery_failed")
            }

            // 拒绝预览（如外部修改/共享冲突）：绝不谎报成功，绝不调用 remove runner，明确展示原因
            var removeInvokedOnRefusal = false
            ctrl.bridgePreviewLoaderForTesting = { hid in
                HostBridgeRemovePreview(
                    ok: true, hostId: hid, title: "Claude Code", mcpAction: "keep_shared", mcpFile: "~/.claude.json",
                    willRemovePaths: [], willPreserveItems: ["路由设置"], refusedReasons: ["refused_shared_config_in_use"],
                    canProceed: false, reloadRequired: false, legacyConfirmToken: nil,
                    legacyCommandSummary: nil, legacyEnvKeys: []
                )
            }
            ctrl.bridgeActionRunnerForTesting = { action, hostId, _ in
                if action == "remove" { removeInvokedOnRefusal = true }
                return HostBridgeActionResult(ok: true, action: action, hostId: hostId, reloadRequired: false, changed: false, refusedReason: nil, messageZh: "unexpected", messageEn: "unexpected", refreshedSnapshot: allDone)
            }
            findButton(in: root, id: "host-bridge-remove:claude")?.performClick(nil)
            if !pumpMainRunLoop(until: { ctrl.inFlightBridgeHosts.isEmpty })
                || removeInvokedOnRefusal
                || !ctrl.currentHostBridgeFeedbackForTesting.contains("共享")
                || !ctrl.currentHostBridgeFeedbackForTesting.contains("无法取消") {
                return (false, "refused_preview_not_protected:\(ctrl.currentHostBridgeFeedbackForTesting)")
            }

            var seenDefCancel = false
            var seenAlertClean = false
            var seenTok: String? = nil
            ctrl.bridgePreviewLoaderForTesting = { hid in
                HostBridgeRemovePreview(
                    ok: true, hostId: hid, title: "Claude Code", mcpAction: "needs_legacy_confirm", mcpFile: "/tmp/demo/.claude.json",
                    willRemovePaths: ["/tmp/demo/.claude.json"], willPreserveItems: ["路由设置", "登录态与会话历史"], refusedReasons: [],
                    canProceed: true, reloadRequired: true, legacyConfirmToken: "legacy-rm-bridge-tok",
                    legacyCommandSummary: "synapse mcp", legacyEnvKeys: ["PATH"]
                )
            }
            ctrl.bridgeConfirmHandlerForTesting = { [weak ctrl] preview, alert in
                guard let ctrl else { return false }
                if let btn0 = alert.buttons.first { seenDefCancel = btn0.title.contains("取消") && btn0.keyEquivalent == "\r" }
                let fullAlert = alert.messageText + "\n" + alert.informativeText
                let (enAlert, requiresConfirmation) = ctrl.buildHostBridgeRemovalAlert(preview: preview, lang: .en)
                seenAlertClean = fullAlert.contains("Claude Code")
                    && fullAlert.contains("MCP")
                    && fullAlert.contains("旧版")
                    && fullAlert.contains(".claude.json")
                    && fullAlert.contains("synapse mcp")
                    && fullAlert.contains("PATH")
                    && requiresConfirmation
                    && enAlert.buttons.first?.keyEquivalent == "\r"
                    && enAlert.buttons.last?.keyEquivalent == ""
                    && enAlert.informativeText.contains("older")
                    && enAlert.informativeText.contains("synapse mcp")
                    && enAlert.informativeText.contains("PATH")
                    && fullAlert.contains("登录态")
                    && fullAlert.contains("会话历史")
                    && fullAlert.contains("路由设置")
                    && (fullAlert.contains("重载") || fullAlert.contains("重启"))
                    && !forbiddenLegacySkillTerms.contains(where: { fullAlert.contains($0) })
                    && !fullAlert.contains("Skill")
                return true
            }
            ctrl.bridgeActionRunnerForTesting = { action, hostId, tok in
                if action == "remove" { seenTok = tok }
                return HostBridgeActionResult(ok: true, action: action, hostId: hostId, reloadRequired: true, changed: true, refusedReason: nil, messageZh: "已取消 MCP 桥接", messageEn: "Disconnected MCP", refreshedSnapshot: mixed)
            }
            findButton(in: root, id: "host-bridge-remove:claude")?.performClick(nil)
            if !pumpMainRunLoop(until: { seenTok != nil && ctrl.inFlightBridgeHosts.isEmpty }) || !seenDefCancel || !seenAlertClean || seenTok != "legacy-rm-bridge-tok" {
                return (false, "legacy_confirm_guard_failed:def=\(seenDefCancel):clean=\(seenAlertClean):tok=\(seenTok ?? "nil")")
            }

            // 过期慢回读保护 + 监控台刷新保态
            let slowStart = DispatchSemaphore(value: 0)
            let slowRel = DispatchSemaphore(value: 0)
            ctrl.bridgeSnapshotLoaderForTesting = {
                slowStart.signal()
                _ = slowRel.wait(timeout: .now() + 2.0)
                return mixed
            }
            ctrl.refreshHostIntegrationStatus(force: true)
            _ = slowStart.wait(timeout: .now() + 1.5)
            ctrl.setHostBridgeSnapshotForRender(allDone, expanded: true)
            ctrl.setHostBridgeFeedback(zh: "保留反馈", en: "Keep Feedback", isWarning: false)
            slowRel.signal()
            _ = pumpMainRunLoop(until: { !ctrl.isRefreshingHostInt })
            ctrl.refreshPermissionsTab(perms: PermissionReport(accessibility: true, screenRecording: true, ready: true, guidance: []))
            if ctrl.currentHostBridgeSnapshotForTesting?.bridgedHostsCount != 8
                || !ctrl.isHostBridgeExpandedForTesting
                || !ctrl.currentHostBridgeFeedbackForTesting.contains("保留反馈") {
                return (false, "stale_refresh_or_monitor_overwrite_failed")
            }
        }

        // 4) 真实隔离 HOME 下经生产 SynapseConfigStore + integrate.py 单格桥接与取消桥接（仅 MCP、零新建 Skill、保护既有 Skill）+ 205 任务/105 对话无上限读取与最早期搜索
        do {
            let envKeys = ["HOME", "CFFIXED_USER_HOME", "SYNAPSE_HOME", "SYNAPSE_DISABLE_LAUNCHCTL", "SYNAPSE_DISABLE_NOTIFICATIONS", "AGY_BRAIN_DIR", "CODEX_HOME", "ZCODE_DB_PATH"]
            var saved: [String: String] = [:]
            for k in envKeys {
                if let raw = getenv(k) { saved[k] = String(cString: raw) }
            }
            let fm = FileManager.default
            let tmpRoot = fm.temporaryDirectory.appendingPathComponent("synapse-r14-selftest-\(UUID().uuidString)")
            let tmpHome = tmpRoot.appendingPathComponent("home")
            let tmpSyn = tmpHome.appendingPathComponent(".agent-synapse")
            let dispDir = tmpSyn.appendingPathComponent("dispatches")
            let convDir = tmpSyn.appendingPathComponent("conversations")
            defer {
                for k in envKeys {
                    if let val = saved[k] { setenv(k, val, 1) } else { unsetenv(k) }
                }
                LocalEnvironmentDetector.invalidateCache()
                DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)
                try? fm.removeItem(at: tmpRoot)
            }
            try? fm.createDirectory(at: dispDir, withIntermediateDirectories: true)
            try? fm.createDirectory(at: convDir, withIntermediateDirectories: true)
            setenv("HOME", tmpHome.path, 1)
            setenv("CFFIXED_USER_HOME", tmpHome.path, 1)
            setenv("SYNAPSE_HOME", tmpSyn.path, 1)
            setenv("SYNAPSE_DISABLE_LAUNCHCTL", "1", 1)
            setenv("SYNAPSE_DISABLE_NOTIFICATIONS", "1", 1)
            setenv("AGY_BRAIN_DIR", tmpRoot.appendingPathComponent("agy").path, 1)
            setenv("CODEX_HOME", tmpRoot.appendingPathComponent("codex").path, 1)
            setenv("ZCODE_DB_PATH", tmpRoot.appendingPathComponent("zdb").path, 1)
            LocalEnvironmentDetector.invalidateCache()
            DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)

            let appsDir = tmpHome.appendingPathComponent("Applications")
            try? fm.createDirectory(at: appsDir, withIntermediateDirectories: true)

            // 预置未安装宿主的残留配置（cursor 含损坏 JSON、windsurf 含外部 MCP），验证绝不靠配置残留推断已安装且零写入
            let curResidue = tmpHome.appendingPathComponent(".cursor/mcp.json")
            let wsResidue = tmpHome.appendingPathComponent(".codeium/windsurf/mcp_config.json")
            try? fm.createDirectory(at: curResidue.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? fm.createDirectory(at: wsResidue.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? "{corrupted-uninstalled-cursor\n".write(to: curResidue, atomically: true, encoding: .utf8)
            try? "{\"mcpServers\":{\"agent-synapse\":{\"command\":\"/opt/ext\"}}}\n".write(to: wsResidue, atomically: true, encoding: .utf8)
            let curBefore = (try? Data(contentsOf: curResidue)) ?? Data()
            let wsBefore = (try? Data(contentsOf: wsResidue)) ?? Data()

            let zcFile = tmpHome.appendingPathComponent(".zcode/cli/config.json")
            let agyFile = tmpHome.appendingPathComponent(".gemini/config/mcp_config.json")
            // 预置既有旧 Skill 副本（验证仅 Skill 仍为未接入，且桥接与取消桥接全程字节级零触碰该文件）
            let zcExistingSkill = tmpHome.appendingPathComponent(".zcode/skills/agent-synapse/SKILL.md")
            let agySkillPath = tmpHome.appendingPathComponent(".gemini/config/skills/agent-synapse/SKILL.md")
            try? fm.createDirectory(at: zcFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? fm.createDirectory(at: agyFile.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? fm.createDirectory(at: zcExistingSkill.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? "{\"mcp\":{\"servers\":{\"other\":{\"command\":\"echo\"}}}}\n".write(to: zcFile, atomically: true, encoding: .utf8)
            try? "{\"mcpServers\":{\"keep\":{\"command\":\"echo\"}}}\n".write(to: agyFile, atomically: true, encoding: .utf8)
            try? "# user-preexisting-skill-do-not-touch\n".write(to: zcExistingSkill, atomically: true, encoding: .utf8)
            try? "{\"taskGroupBy\":\"caller\",\"unrelatedKeep\":\"ok\"}\n".write(to: tmpSyn.appendingPathComponent("config.json"), atomically: true, encoding: .utf8)
            let agyBefore = (try? Data(contentsOf: agyFile)) ?? Data()
            let zcSkillBefore = (try? Data(contentsOf: zcExistingSkill)) ?? Data()

            let (ctrl, _, root) = makeCtrl()
            var previewPaths: [String] = []
            var cancelAlertBody = ""
            ctrl.bridgeConfirmHandlerForTesting = { p, alert in
                previewPaths = p.willRemovePaths
                cancelAlertBody = alert.messageText + "\n" + alert.informativeText
                return true
            }
            ctrl.toggleHostBridgeExpanded()

            // 4a) 0 个真实安装宿主（虽磁盘有残留配置，全部属于未安装残留）：分母必须为 0/0，展示空态，禁用一键桥接全部
            ctrl.refreshHostIntegrationStatus(force: true)
            if !pumpMainRunLoop(until: { ctrl.currentHostBridgeSnapshotForTesting != nil && !ctrl.isRefreshingHostInt }, timeout: 8.0) {
                let cliNow = SynapseConfigStore.resolveSynapseCLIPath() ?? "nil"
                let syncSnap = SynapseConfigStore.loadHostBridgeSnapshot()
                return (false, "real_bridge_status_load_timeout:cli=\(cliNow):syncSnap=\(syncSnap != nil):refreshing=\(ctrl.isRefreshingHostInt):failed=\(ctrl.hostBridgeLoadFailed)")
            }
            root.layoutSubtreeIfNeeded()
            if ctrl.currentHostBridgeSnapshotForTesting?.availableCount != 0
                || ctrl.hostIntButton?.isEnabled != false
                || findView(in: root, id: "host-bridge-empty-state") == nil {
                return (false, "real_bridge_zero_installed_not_empty:\(ctrl.currentHostBridgeSnapshotForTesting?.availableCount ?? -1)")
            }

            // 4b) 安装 ZCode.app 与 Antigravity.app -> 触发手动刷新 -> 动态变为 0/2（热度顺序 agy, zcode；ZCode 仅有旧 Skill 必须为未接入）
            let zcodeApp = appsDir.appendingPathComponent("ZCode.app")
            let agyApp = appsDir.appendingPathComponent("Antigravity.app")
            try? fm.createDirectory(at: zcodeApp, withIntermediateDirectories: true)
            try? fm.createDirectory(at: agyApp, withIntermediateDirectories: true)
            ctrl.handleManualRefresh()
            if !pumpMainRunLoop(until: { ctrl.currentHostBridgeSnapshotForTesting?.availableCount == 2 && !ctrl.isRefreshingHostInt }, timeout: 8.0) {
                return (false, "real_bridge_refresh_add_failed:\(ctrl.currentHostBridgeSnapshotForTesting?.availableCount ?? -1)")
            }
            root.layoutSubtreeIfNeeded()
            if ctrl.currentHostBridgeSnapshotForTesting?.availableHosts.map(\.id) != ["agy", "zcode"]
                || ctrl.currentHostBridgeSnapshotForTesting?.host(id: "zcode")?.bridgeState != .disconnected
                || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 0/2")
                || ctrl.hostIntButton?.isEnabled != true {
                return (false, "real_bridge_subset_2_state_wrong")
            }

            // 4c) 单格桥接 ZCode -> 变为 1/2（仅 MCP 即 .connected），agy/既有 Skill/未安装残留零写入
            findButton(in: root, id: "host-bridge-apply:zcode")?.performClick(nil)
            if !pumpMainRunLoop(until: { ctrl.inFlightBridgeHosts.isEmpty && ctrl.currentHostBridgeSnapshotForTesting?.host(id: "zcode")?.bridgeState == .connected }, timeout: 8.0) {
                return (false, "real_bridge_apply_zcode_failed")
            }
            if ((try? Data(contentsOf: agyFile)) ?? Data()) != agyBefore
                || ((try? Data(contentsOf: zcExistingSkill)) ?? Data()) != zcSkillBefore
                || ((try? Data(contentsOf: curResidue)) ?? Data()) != curBefore
                || ((try? Data(contentsOf: wsResidue)) ?? Data()) != wsBefore
                || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 1/2") {
                return (false, "real_bridge_touched_other_host_or_bad_count")
            }

            // 4d) 批量「一键桥接全部」-> 仅为已安装的 agy 写入 MCP（不写 Skill），变为 2/2；未安装残留零写入
            ctrl.hostIntButton?.performClick(nil)
            if !pumpMainRunLoop(until: { !ctrl.isBatchBridging && ctrl.currentHostBridgeSnapshotForTesting?.availableBridgedCount == 2 }, timeout: 8.0) {
                return (false, "real_bridge_batch_subset_failed")
            }
            if fm.fileExists(atPath: agySkillPath.path)
                || ((try? Data(contentsOf: zcExistingSkill)) ?? Data()) != zcSkillBefore
                || ((try? Data(contentsOf: curResidue)) ?? Data()) != curBefore
                || ((try? Data(contentsOf: wsResidue)) ?? Data()) != wsBefore
                || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 2/2") {
                return (false, "real_bridge_batch_touched_skill_or_uninstalled_residue")
            }

            // 4e) 单格取消桥接 ZCode -> 弹窗无旧 Skill 术语且仅列 MCP 路径 -> 变为 1/2，既有 Skill 完好保留，再卸载 ZCode.app 并手动刷新 -> 动态移除为 1/1（仅剩 agy）
            root.layoutSubtreeIfNeeded()
            findButton(in: root, id: "host-bridge-remove:zcode")?.performClick(nil)
            if !pumpMainRunLoop(until: { ctrl.inFlightBridgeHosts.isEmpty && ctrl.currentHostBridgeSnapshotForTesting?.host(id: "zcode")?.bridgeState == .disconnected }, timeout: 8.0) {
                return (false, "real_bridge_remove_zcode_failed")
            }
            let zcAfter = (try? String(contentsOf: zcFile, encoding: .utf8)) ?? ""
            let zcDataAfterRemove = (try? Data(contentsOf: zcFile)) ?? Data()
            let cfgAfter = (try? String(contentsOf: tmpSyn.appendingPathComponent("config.json"), encoding: .utf8)) ?? ""
            if previewPaths.isEmpty
                || previewPaths.contains(where: { $0.lowercased().contains("skill") })
                || cancelAlertBody.contains("Skill")
                || !cancelAlertBody.contains("ZCode")
                || !zcAfter.contains("\"other\"")
                || zcAfter.contains("\"agent-synapse\"")
                || ((try? Data(contentsOf: zcExistingSkill)) ?? Data()) != zcSkillBefore
                || !cfgAfter.contains("\"unrelatedKeep\"") {
                return (false, "real_bridge_remove_cleanup_or_preserve_failed")
            }
            try? fm.removeItem(at: zcodeApp)
            ctrl.handleManualRefresh()
            if !pumpMainRunLoop(until: { ctrl.currentHostBridgeSnapshotForTesting?.availableCount == 1 && !ctrl.isRefreshingHostInt }, timeout: 8.0) {
                return (false, "real_bridge_refresh_remove_failed")
            }
            root.layoutSubtreeIfNeeded()
            if ctrl.currentHostBridgeSnapshotForTesting?.availableHosts.map(\.id) != ["agy"]
                || !(ctrl.hostIntSubLabel?.stringValue ?? "").contains("已接入 1/1")
                || ((try? Data(contentsOf: zcFile)) ?? Data()) != zcDataAfterRemove {
                return (false, "real_bridge_after_uninstall_state_wrong")
            }

            // 205 条任务（>200）+ 105 个对话（>100）验证监控台计数与历史搜索无静默截断漏项
            let now = Int(Date().timeIntervalSince1970)
            for i in 0..<205 {
                let tid = String(format: "a1400000%024x", i)
                let td = dispDir.appendingPathComponent(tid)
                try? fm.createDirectory(at: td, withIntermediateDirectories: true)
                let rec: [String: Any] = [
                    "task": tid, "mode": "desktop", "callerAgent": "codex", "callerSession": "caller-\(i % 5)",
                    "targetAgent": "agy", "targetSession": "target-\(i % 3)",
                    "status": "done", "event": "stop",
                    "updatedAt": now - i * 10, "createdAt": now - i * 10 - 5,
                    "title": "UNBOUNDED_TASK_\(i)", "summary": "UNBOUNDED_TASK_\(i)", "summaryFull": "UNBOUNDED_TASK_\(i)",
                ]
                if let d = try? JSONSerialization.data(withJSONObject: rec) {
                    try? d.write(to: td.appendingPathComponent("task.json"))
                }
            }
            for c in 0..<105 {
                let cid = String(format: "conv-1400%012x", c)
                let cObj: [String: Any] = [
                    "conversationId": cid, "createdAt": now - c * 10 - 5, "updatedAt": now - c * 10,
                    "topic": "UNBOUNDED_CONV_\(c)",
                    "participants": [["agent": "codex", "session": "caller-0"], ["agent": "agy", "session": "target-0"]],
                    "messages": [[
                        "messageId": String(format: "msg-1400%012x", c), "conversationId": cid, "kind": "message",
                        "fromAgent": "codex", "fromSession": "caller-0", "toAgent": "agy", "toSession": "target-0",
                        "status": "done", "deliveryState": "delivered_verified", "receiptVerified": true,
                        "createdAt": now - c * 10, "updatedAt": now - c * 10,
                        "summary": "UNBOUNDED_MSG_\(c)", "summaryFull": "UNBOUNDED_MSG_\(c)",
                    ]],
                ]
                if let d = try? JSONSerialization.data(withJSONObject: cObj) {
                    try? d.write(to: convDir.appendingPathComponent("\(cid).json"))
                }
            }
            let loadedTasks = DispatchTaskSummary.loadRecentFast(limit: Int.max)
            let loadedConvs = ConversationRecord.loadAll(limit: Int.max)
            if loadedTasks.count != 205 || loadedConvs.count != 105 {
                return (false, "unbounded_load_truncated_tasks=\(loadedTasks.count)_convs=\(loadedConvs.count)")
            }
            ctrl.selectTab(.tasks)
            ctrl.recentTasksCache = loadedTasks
            ctrl.recentConversationsCache = loadedConvs
            ctrl.refreshTasksTab(tasks: loadedTasks, force: true)
            root.layoutSubtreeIfNeeded()
            if !(ctrl.taskSummaryLabel?.stringValue ?? "").contains("205 条任务") {
                return (false, "unbounded_task_summary_wrong:\(ctrl.taskSummaryLabel?.stringValue ?? "")")
            }
            ctrl.taskSearchField?.stringValue = "UNBOUNDED_TASK_204"
            if let sf = ctrl.taskSearchField { ctrl.handleTaskSearchChanged(sf) }
            root.layoutSubtreeIfNeeded()
            let foundOldestTask = collectAllViews(in: ctrl.taskStackView!).compactMap { ($0 as? NSTextField)?.stringValue }.contains { $0.contains("UNBOUNDED_TASK_204") }
            if !foundOldestTask { return (false, "unbounded_search_missed_task_204") }
            ctrl.taskSearchField?.stringValue = ""
            if let sf = ctrl.taskSearchField { ctrl.handleTaskSearchChanged(sf) }

            ctrl.taskGroupPopup?.selectItem(at: 2)
            if let pop = ctrl.taskGroupPopup { ctrl.handleTaskGroupChanged(pop) }
            ctrl.recentConversationsCache = loadedConvs
            ctrl.refreshTasksTab(tasks: loadedTasks, force: true)
            root.layoutSubtreeIfNeeded()
            if ctrl.taskScopeControl?.label(forSegment: 0) != "未归档 (105)" {
                return (false, "unbounded_conv_count_wrong:\(ctrl.taskScopeControl?.label(forSegment: 0) ?? "")")
            }
            ctrl.taskSearchField?.stringValue = "UNBOUNDED_CONV_104"
            if let sf = ctrl.taskSearchField { ctrl.handleTaskSearchChanged(sf) }
            root.layoutSubtreeIfNeeded()
            let foundOldestConv = collectAllViews(in: ctrl.taskStackView!).compactMap { ($0 as? NSTextField)?.stringValue }.contains { $0.contains("UNBOUNDED_CONV_104") }
            if !foundOldestConv { return (false, "unbounded_search_missed_conv_104") }
        }

        let geom = MainConsoleWindowController.verifyPermissionsBridgeLayoutNoOverlap()
        if !geom.ok { return (false, "bridge_geom_failed:\(geom.detail)") }
        return (true, "ok")
    }

    /// R16 仅 MCP 宿主桥接模型兼容旧快照、仅 MCP 预览过滤与中英文安全撤销弹窗验证（纯内存）
    static func selfTestR16MCPOnlyBridgeModelAndAlerts() -> (Bool, String) {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        // 1) 兼容含历史 Skill / partial / missing_skill / missing_mcp / corrupted skill 字段的旧快照 JSON
        let legacyStatusPayload: [String: Any] = [
            "ledgerCorrupted": false,
            "supportedHostsCount": 8,
            "hosts": [
                // 仅 MCP 缺 Skill 的旧快照 -> 必须归为 .connected 且计入分子
                [
                    "id": "codex", "title": "Codex", "installed": true, "disabled": false,
                    "mcpConfigured": true, "mcpOwnership": "managed_unmodified", "mcpSharedWith": [],
                    "skillSupported": true, "skillConfigured": false, "skillOwnership": "absent",
                    "bridgeState": "partial", "statusDetail": "missing_skill", "canComplete": true, "ready": false,
                    "mcpFile": "~/.codex/config.toml",
                ],
                // 仅有旧 Skill 无 MCP 的旧快照 -> 必须归为 .disconnected 且不计入分子
                [
                    "id": "opencode", "title": "OpenCode", "installed": true, "disabled": false,
                    "mcpConfigured": false, "mcpOwnership": "absent", "mcpSharedWith": [],
                    "skillSupported": true, "skillConfigured": true, "skillOwnership": "managed_unmodified",
                    "bridgeState": "partial", "statusDetail": "missing_mcp", "canComplete": true, "canCancelManaged": true, "ready": false,
                    "mcpFile": "~/.config/opencode/opencode.json",
                ],
                // 旧 Skill 目录损坏但 MCP 有效 -> 必须归为 .connected（损坏旧 Skill 绝不阻断 MCP 状态）
                [
                    "id": "claude", "title": "Claude Code", "installed": true, "disabled": false,
                    "mcpConfigured": true, "mcpOwnership": "managed_unmodified", "mcpSharedWith": [],
                    "skillSupported": true, "skillConfigured": false, "skillOwnership": "corrupted",
                    "bridgeState": "conflict", "statusDetail": "corrupted_config", "ready": false,
                    "mcpFile": "~/.claude.json",
                ],
                // 外部自建 MCP（非托管、非历史可信）-> .connectedExternal, canCancelManaged == false
                [
                    "id": "cursor", "title": "Cursor", "installed": true, "disabled": false,
                    "mcpConfigured": true, "mcpOwnership": "unverified_provenance", "legacyConfirmable": false,
                    "mcpFile": "~/.cursor/mcp.json",
                ],
                // 共享配置 MCP -> .connected, canCancelManaged == false
                [
                    "id": "agy", "title": "Antigravity", "installed": true, "disabled": false,
                    "mcpConfigured": true, "mcpOwnership": "managed_unmodified", "mcpSharedWith": ["cursor"],
                    "mcpFile": "~/.gemini/config/mcp_config.json",
                ],
                // MCP 配置文件损坏 -> .conflict, canCancelManaged == false
                [
                    "id": "zcode", "title": "ZCode", "installed": true, "disabled": false,
                    "mcpConfigured": false, "mcpOwnership": "corrupted",
                    "mcpFile": "~/.zcode/cli/config.json",
                ],
                // 未安装宿主 -> 彻底过滤
                [
                    "id": "windsurf", "title": "Windsurf", "installed": false, "disabled": false,
                    "mcpConfigured": true, "mcpOwnership": "managed_unmodified",
                    "mcpFile": "~/.codeium/windsurf/mcp_config.json",
                ],
            ],
        ]
        guard let snap = SynapseConfigStore.parseHostBridgeSnapshot(from: legacyStatusPayload) else {
            return (false, "parse_legacy_status_failed")
        }
        guard snap.availableCount == 6,
              snap.availableBridgedCount == 4,
              snap.availableConflictCount == 1,
              snap.host(id: "windsurf") == nil,
              snap.host(id: "codex")?.bridgeState == .connected,
              snap.host(id: "codex")?.canCancelManaged == true,
              snap.host(id: "codex")?.ready == true,
              snap.host(id: "opencode")?.bridgeState == .disconnected,
              snap.host(id: "opencode")?.canCancelManaged == false,
              snap.host(id: "claude")?.bridgeState == .connected,
              snap.host(id: "claude")?.canCancelManaged == true,
              snap.host(id: "cursor")?.bridgeState == .connectedExternal,
              snap.host(id: "cursor")?.canCancelManaged == false,
              snap.host(id: "agy")?.bridgeState == .connected,
              snap.host(id: "agy")?.canCancelManaged == false,
              snap.host(id: "zcode")?.bridgeState == .conflict,
              snap.host(id: "zcode")?.canCancelManaged == false else {
            return (false, "legacy_status_mcp_only_semantics_mismatch:avail=\(snap.availableCount):bridged=\(snap.availableBridgedCount):conflict=\(snap.availableConflictCount)")
        }

        // 2) preview-remove 过滤旧 Skill 路径、旧 Skill 保留项与旧 Skill 拒绝码；仅 Skill 可删时绝不放行撤销
        let skillOnlyLegacyPreviewJson: [String: Any] = [
            "ok": true, "id": "cursor", "title": "Cursor",
            "mcpAction": "keep_unverified", "skillAction": "will_remove_managed",
            "willRemovePaths": ["/tmp/home/.cursor/skills/agent-synapse/SKILL.md"],
            "willPreserveItems": ["用户自定义 MCP", "登录态与会话历史", "来源不明/自建独立 Skill"],
            "refusedReasons": ["refused_unverified_provenance", "refused_unverified_skill"],
            "canProceed": true, "reloadRequired": false,
        ]
        let blockedPreview = SynapseConfigStore.parseHostBridgeRemovePreview(from: skillOnlyLegacyPreviewJson, requestedHostId: "cursor")
        guard !blockedPreview.canProceed,
              blockedPreview.willRemovePaths.isEmpty,
              blockedPreview.refusedReasons == ["refused_unverified_provenance"],
              !blockedPreview.willPreserveItems.contains(where: { $0.lowercased().contains("skill") }) else {
            return (false, "preview_failed_to_ignore_legacy_skill")
        }

        // 3) 中英文取消桥接弹窗文案清晰完整、零旧术语
        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        let normalPreview = HostBridgeRemovePreview(
            ok: true, hostId: "codex", title: "Codex", mcpAction: "will_remove_managed",
            mcpFile: "/Users/demo/.codex/config.toml",
            willRemovePaths: ["/Users/demo/.codex/config.toml"],
            willPreserveItems: ["用户自定义 MCP", "其他宿主配置", "路由设置", "登录态与会话历史"],
            refusedReasons: [], canProceed: true, reloadRequired: true,
            legacyConfirmToken: nil, legacyCommandSummary: nil, legacyEnvKeys: []
        )
        let (zhAlert, zhLegacy) = ctrl.buildHostBridgeRemovalAlert(preview: normalPreview, lang: .zh)
        let zhFull = zhAlert.messageText + "\n" + zhAlert.informativeText
        guard !zhLegacy,
              zhFull.contains("Codex"),
              zhFull.contains("MCP"),
              zhFull.contains(".codex/config.toml"),
              zhFull.contains("用户自定义"),
              zhFull.contains("登录态"),
              zhFull.contains("会话历史"),
              zhFull.contains("路由设置"),
              zhFull.contains("重载"),
              !zhFull.contains("Skill"),
              !forbiddenLegacySkillTerms.contains(where: { zhFull.contains($0) }) else {
            return (false, "zh_cancel_alert_incomplete_or_has_legacy:\(zhFull)")
        }
        let (enAlert, enLegacy) = ctrl.buildHostBridgeRemovalAlert(preview: normalPreview, lang: .en)
        let enFull = enAlert.messageText + "\n" + enAlert.informativeText
        guard !enLegacy,
              enFull.contains("Codex"),
              enFull.contains("MCP"),
              enFull.contains(".codex/config.toml"),
              enFull.lowercased().contains("custom"),
              enFull.lowercased().contains("login"),
              enFull.lowercased().contains("history"),
              enFull.lowercased().contains("routing"),
              enFull.lowercased().contains("reload"),
              !enFull.contains("Skill"),
              !forbiddenLegacySkillTerms.contains(where: { enFull.contains($0) }) else {
            return (false, "en_cancel_alert_incomplete_or_has_legacy:\(enFull)")
        }

        return (true, "ok")
    }

    /// 任务监控台双阶段首屏性能、单次流式锚点恢复、批量 SQLite 签名刷新与并发过期回调丢弃自检（纯隔离临时目录，不碰真实会话与配置）
    static func selfTestTwoPhasePerfAndRefresh() -> (ok: Bool, detail: String) {
        let fm = FileManager.default
        let tmpDir = fm.temporaryDirectory.appendingPathComponent("synapse-perf-st-\(UUID().uuidString)")
        let isoHome = tmpDir.appendingPathComponent("synapse-home")
        let dispDir = isoHome.appendingPathComponent("dispatches")
        let agyRoot = tmpDir.appendingPathComponent("antigravity")
        let brainDir = agyRoot.appendingPathComponent("brain")
        let sessId = "11111111-2222-3333-4444-555555555555"
        let logsDir = brainDir.appendingPathComponent(sessId).appendingPathComponent(".system_generated/logs")
        try? fm.createDirectory(at: dispDir, withIntermediateDirectories: true)
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: tmpDir) }

        let prevHome = getenv("SYNAPSE_HOME").map { String(cString: $0) }
        let prevBrain = getenv("AGY_BRAIN_DIR").map { String(cString: $0) }
        defer {
            if let v = prevHome { setenv("SYNAPSE_HOME", v, 1) } else { unsetenv("SYNAPSE_HOME") }
            if let v = prevBrain { setenv("AGY_BRAIN_DIR", v, 1) } else { unsetenv("AGY_BRAIN_DIR") }
            DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)
        }
        setenv("SYNAPSE_HOME", isoHome.path, 1)
        setenv("AGY_BRAIN_DIR", brainDir.path, 1)
        DispatchTaskSummary.invalidateSessionMetaCache(clearAnchorCache: true)

        // 1) 创建 SQLite conversation_summaries.db
        let dbPath = agyRoot.appendingPathComponent("conversation_summaries.db").path
        var db: OpaquePointer?
        guard sqlite3_open(dbPath, &db) == SQLITE_OK, let h = db else {
            return (false, "sqlite_open_failed")
        }
        sqlite3_exec(h, "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT);", nil, nil, nil)
        sqlite3_exec(h, "INSERT INTO conversation_summaries VALUES ('\(sessId)', 'InitialPerfTitle');", nil, nil, nil)
        sqlite3_close(h)

        // 2) 创建 ~4MB transcript_full.jsonl，含 4 条历史锚点任务
        let transcriptURL = logsDir.appendingPathComponent("transcript_full.jsonl")
        var jsonlLines: [String] = []
        let padPayload = String(repeating: "x", count: 8000)
        for step in 1...400 {
            jsonlLines.append("{\"step_index\":\(step),\"type\":\"TOOL_OUTPUT\",\"status\":\"DONE\",\"content\":\"\(padPayload)\"}")
        }
        let nowTs = Int(Date().timeIntervalSince1970)
        for i in 1...4 {
            let tid = String(format: "aa0000000000000000000000000000%02x", i)
            let marker = "[synapse:\(tid)]"
            let inner = "\(marker)\n\n优化任务监控台第 \(i) 项延迟"
            let sha = TaskSummaryExtractor.sha256Hex(inner)
            let stepIdx = 400 + i
            let rowObj: [String: Any] = [
                "step_index": stepIdx,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": "<USER_REQUEST>\n\(inner)\n</USER_REQUEST>",
            ]
            if let d = try? JSONSerialization.data(withJSONObject: rowObj), let s = String(data: d, encoding: .utf8) {
                jsonlLines.append(s)
            }
            let tdir = dispDir.appendingPathComponent(tid)
            try? fm.createDirectory(at: tdir, withIntermediateDirectories: true)
            let taskObj: [String: Any] = [
                "task": tid,
                "callerAgent": "codex",
                "callerSession": "019f0001-0000-7000-8000-000000000d53",
                "targetAgent": "agy",
                "targetSession": sessId,
                "status": "done",
                "updatedAt": nowTs - i,
                "marker": marker,
                "sha256": sha,
                "binding": ["anchor": stepIdx, "transcript": transcriptURL.path],
            ]
            if let d = try? JSONSerialization.data(withJSONObject: taskObj) {
                try? d.write(to: tdir.appendingPathComponent("task.json"))
            }
        }
        // 再补 29 条未归档 + 9 条已归档常规记录，组成 42 条隔离数据集
        for i in 5...42 {
            let tid = String(format: "bb0000000000000000000000000000%02x", i)
            let tdir = dispDir.appendingPathComponent(tid)
            try? fm.createDirectory(at: tdir, withIntermediateDirectories: true)
            var taskObj: [String: Any] = [
                "task": tid,
                "callerAgent": "codex",
                "callerSession": "019f0001-0000-7000-8000-000000000d53",
                "targetAgent": "agy",
                "targetSession": sessId,
                "status": "done",
                "summary": "常规派单摘要 \(i)",
                "updatedAt": nowTs - i,
            ]
            if i > 33 {
                taskObj["archivedAt"] = nowTs - 100
            }
            if let d = try? JSONSerialization.data(withJSONObject: taskObj) {
                try? d.write(to: tdir.appendingPathComponent("task.json"))
            }
        }
        try? (jsonlLines.joined(separator: "\n") + "\n").write(to: transcriptURL, atomically: true, encoding: .utf8)

        // Phase 1: 冷首屏快读不查 DB、不扫大文件，立刻出全部 42 条
        let tFast = CFAbsoluteTimeGetCurrent()
        let fastTasks = DispatchTaskSummary.loadRecentFast(limit: 200)
        let fastMs = (CFAbsoluteTimeGetCurrent() - tFast) * 1000.0
        guard fastTasks.count == 42 else { return (false, "fast_count_\(fastTasks.count)") }
        guard fastMs < 250.0 else { return (false, "fast_too_slow_\(Int(fastMs))ms") }
        guard fastTasks.allSatisfy({ $0.sessionTitle == nil }) else { return (false, "fast_should_not_query_db") }

        // Phase 2: 完整富化一次流式扫完 4 条历史锚点 + 批量查出真实标题
        let tFull = CFAbsoluteTimeGetCurrent()
        let fullTasks = DispatchTaskSummary.loadRecent(limit: 200)
        let fullMs = (CFAbsoluteTimeGetCurrent() - tFull) * 1000.0
        guard fullTasks.count == 42 else { return (false, "full_count_\(fullTasks.count)") }
        guard fullMs < 1500.0 else { return (false, "full_too_slow_\(Int(fullMs))ms") }
        guard fullTasks.allSatisfy({ $0.sessionTitle == "InitialPerfTitle" }) else { return (false, "full_missing_title") }
        let recovered4 = fullTasks.filter { $0.task.hasPrefix("aa00") && ($0.workSummary?.contains("优化任务监控台第") == true) }
        guard recovered4.count == 4 else { return (false, "anchor_recovered_\(recovered4.count)") }

        // 3) 变更检测：SQLite 标题改名后无需等 15s 立即生效（不永久缓存旧值）
        var db2: OpaquePointer?
        if sqlite3_open(dbPath, &db2) == SQLITE_OK, let h2 = db2 {
            sqlite3_exec(h2, "UPDATE conversation_summaries SET title = 'RenamedPerfTitle' WHERE conversation_id = '\(sessId)';", nil, nil, nil)
            sqlite3_close(h2)
        }
        let renamedTasks = DispatchTaskSummary.loadRecent(limit: 200)
        guard renamedTasks.allSatisfy({ $0.sessionTitle == "RenamedPerfTitle" }) else {
            return (false, "stale_title_after_db_update")
        }

        // 4) 控制器双阶段渲染 + 过期 generation 回调丢弃 + 任务新增/更新/删除即时响应
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.groupExpandState = [:]
        ctrl.buildWindow()
        ctrl.selectTab(.tasks)
        ctrl.refreshGeneration = 5
        ctrl.applyTasksRefresh(tasks: fastTasks, permsReady: true, force: true)
        guard ctrl.recentTasksCache.count == 42 else { return (false, "ctrl_phase1_count") }
        // 投递过期 generation=4（带旧标题），必须被直接丢弃
        ctrl.applyAsyncEnrichmentResult(generation: 4, tasks: fullTasks, conversations: [], participantTitles: [:], permsReady: true)
        if ctrl.recentTasksCache.first?.sessionTitle == "InitialPerfTitle" {
            return (false, "stale_generation_not_discarded")
        }
        // 投递当前 generation=5（带新标题），应增量更新
        ctrl.applyAsyncEnrichmentResult(generation: 5, tasks: renamedTasks, conversations: [], participantTitles: [:], permsReady: true)
        guard ctrl.recentTasksCache.first?.sessionTitle == "RenamedPerfTitle" else {
            return (false, "fresh_generation_not_applied")
        }
        // 删除一条任务后 loadRecentFast 立刻感知变化
        try? fm.removeItem(at: dispDir.appendingPathComponent("bb00000000000000000000000000002a"))
        let afterDelete = DispatchTaskSummary.loadRecentFast(limit: 200)
        guard afterDelete.count == 41 else { return (false, "delete_not_reflected_\(afterDelete.count)") }

        return (true, "ok")
    }

    /// 离线多尺寸多语言渲染（纯内存切换语言与展开态，绝不改写 config.json、UserDefaults 或真实会话状态）
    static func renderSnapshots(outDir: String, includeExpanded: Bool = false) -> Bool {
        try? FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.groupExpandState = [:]
        ctrl.buildWindow()
        guard let win = ctrl.window, let root = win.contentView else { return false }

        let prevOverride = L10n.overrideLang
        defer { L10n.overrideLang = prevOverride }

        enum BridgeRenderMode {
            case none
            case collapsedMixed
            case expandedMixed
            case expandedAll
            case collapsedLocalSubset
            case expandedLocalSubset
            case expandedEmptyZero
            case expandedSingle
        }

        struct RenderCase {
            let name: String
            let lang: AppLang
            let tab: ConsoleTab
            let size: NSSize
            let forceExpandGroups: Bool
            let forceExpandHistory: Bool
            let openFirstDetail: Bool
            let bridgeMode: BridgeRenderMode

            init(
                name: String,
                lang: AppLang,
                tab: ConsoleTab,
                size: NSSize,
                forceExpandGroups: Bool,
                forceExpandHistory: Bool,
                openFirstDetail: Bool,
                bridgeMode: BridgeRenderMode = .none
            ) {
                self.name = name
                self.lang = lang
                self.tab = tab
                self.size = size
                self.forceExpandGroups = forceExpandGroups
                self.forceExpandHistory = forceExpandHistory
                self.openFirstDetail = openFirstDetail
                self.bridgeMode = bridgeMode
            }
        }

        let baseCases: [RenderCase] = [
            RenderCase(name: "console-zh-normal.png", lang: .zh, tab: .routing, size: NSSize(width: 920, height: 690), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false),
            RenderCase(name: "console-en-wide.png", lang: .en, tab: .routing, size: NSSize(width: 1220, height: 780), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false),
            RenderCase(name: "console-zh-tasks.png", lang: .zh, tab: .tasks, size: NSSize(width: 920, height: 690), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false),
            RenderCase(name: "console-zh-permissions.png", lang: .zh, tab: .permissions, size: NSSize(width: 920, height: 760), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedLocalSubset),
        ]
        let nowTs = Int(Date().timeIntervalSince1970)
        // 含 5 条同会话任务（默认展示最近 3 条 +「查看更早的 2 条」）、1 条运行中与 1 条需关注任务、及已归档组，用于全面展示 R13 交互状态
        let demoTasks: [DispatchTaskSummary] = [
            DispatchTaskSummary(
                task: "a8f19c20d4b741e29c3a",
                mode: "desktop",
                transport: "desktop_app",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "zcode",
                targetSession: "sess_fe01",
                sessionTitle: "Refactor Virtualized Chat List",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "working",
                event: "working",
                updatedAt: nowTs - 18,
                groupId: "sprint-1",
                wakeMode: "app",
                cwd: nil,
                promptPreview: "Optimize virtual list scroll jank",
                workSummary: "优化虚拟聊天列表滚动掉帧与定位偏移",
                workSummaryFull: "优化虚拟聊天列表滚动掉帧与定位偏移",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "7c2e41b9f01248d1a90e",
                mode: "desktop",
                transport: "desktop_app",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "zcode",
                targetSession: "sess_fe01",
                sessionTitle: "Refactor Virtualized Chat List",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "woken",
                event: "stop",
                updatedAt: nowTs - 420,
                groupId: nil,
                wakeMode: "app",
                cwd: nil,
                promptPreview: "Verify scroll anchor stability",
                workSummary: "验证长会话锚点稳定性与回归用例",
                workSummaryFull: "验证长会话锚点稳定性与回归用例",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "6b1d30a8e90137c098ff",
                mode: "desktop",
                transport: "desktop_app",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "zcode",
                targetSession: "sess_fe01",
                sessionTitle: "Refactor Virtualized Chat List",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "done",
                event: "stop",
                updatedAt: nowTs - 900,
                groupId: nil,
                wakeMode: "app",
                cwd: nil,
                promptPreview: "Benchmark diff reconciliation latency",
                workSummary: "压测列表增量渲染耗时并消除多余重绘",
                workSummaryFull: "压测列表增量渲染耗时并消除多余重绘",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "5a0c29f7d89026bf87ee",
                mode: "desktop",
                transport: "desktop_app",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "zcode",
                targetSession: "sess_fe01",
                sessionTitle: "Refactor Virtualized Chat List",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "done",
                event: "stop",
                updatedAt: nowTs - 1800,
                groupId: nil,
                wakeMode: "app",
                cwd: nil,
                promptPreview: "Add keyboard navigation unit tests",
                workSummary: "补齐键盘焦点导航与 Space/Enter 展开单测",
                workSummaryFull: "补齐键盘焦点导航与 Space/Enter 展开单测",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "49fb18e6c78915ae76dd",
                mode: "desktop",
                transport: "desktop_app",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "zcode",
                targetSession: "sess_fe01",
                sessionTitle: "Refactor Virtualized Chat List",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "done",
                event: "stop",
                updatedAt: nowTs - 3200,
                groupId: nil,
                wakeMode: "app",
                cwd: nil,
                promptPreview: "Baseline scroll memory profile",
                workSummary: "采集初始长列表滚动帧率与内存基线报告",
                workSummaryFull: "采集初始长列表滚动帧率与内存基线报告",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "4e10cd92f1a740b8921c",
                mode: "desktop",
                transport: "cli",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "codex",
                targetSession: "cx_demo_01",
                sessionTitle: "Review Agent Synapse Monitor",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "deferred_draft",
                event: nil,
                recoveryState: "deferred_retryable",
                recoveryReason: "preflight_shared_editor_non_atomic_submit",
                recoveryAction: "wake_retry",
                updatedAt: nowTs - 600,
                groupId: nil,
                wakeMode: "cli",
                cwd: nil,
                promptPreview: "Check narrow header & icon rendering",
                workSummary: "核对 680 窄窗英文计数与 Codex 图标渲染",
                workSummaryFull: "核对 680 窄窗英文计数与 Codex 图标渲染",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "3d90ab12e5c140f3b112",
                mode: "protocol",
                transport: "cli",
                callerAgent: "codex",
                callerSession: "demo-be-02",
                callerTitle: "Backend Release Checklist",
                targetAgent: "claude",
                targetSession: "cl_review_99",
                sessionTitle: "Security Audit: Auth Token Refresh",
                isArchived: false,
                synapseArchivedAt: nil,
                status: "woken",
                event: "stop",
                updatedAt: nowTs - 1260,
                groupId: nil,
                wakeMode: "tui",
                cwd: nil,
                promptPreview: "Audit token rotation edge cases",
                workSummary: "审计令牌轮换边界并补齐异常单测",
                workSummaryFull: "审计令牌轮换边界并补齐异常单测",
                resultFilePath: nil
            ),
            DispatchTaskSummary(
                task: "91e4f0a2b81349c0e774",
                mode: "protocol",
                transport: "acp",
                callerAgent: "agy",
                callerSession: "demo-lead-01",
                callerTitle: "Main Architecture Review",
                targetAgent: "opencode",
                targetSession: "ses_oc_77",
                sessionTitle: "Generate Unit Tests via ACP",
                isArchived: false,
                synapseArchivedAt: nowTs - 1800,
                status: "done",
                event: "stop",
                updatedAt: nowTs - 3600,
                groupId: nil,
                wakeMode: "acp",
                cwd: nil,
                promptPreview: "Add edge-case tests for parser",
                workSummary: "补充解析器边界单测与失败回滚用例",
                workSummaryFull: "补充解析器边界单测与失败回滚用例",
                resultFilePath: nil
            ),
        ]
        let demoDetail = DispatchTaskDetail(
            taskId: "a8f19c20d4b741e29c3a",
            requestToken: 1,
            isConversationMessageOnly: false,
            mode: "desktop",
            transport: "desktop_app",
            callerAgent: "agy",
            callerSession: "demo-lead-01",
            targetAgent: "zcode",
            targetSession: "sess_fe01",
            conversationId: nil,
            messageId: nil,
            replyToMessageId: nil,
            instructionText: "优化虚拟聊天列表在 1000+ 条消息高频更新时的滚动掉帧与锚点偏移，保持原生滚动手势流畅并补齐 680/820/920 宽度回归验证。",
            instructionSource: "prompt",
            executionStatus: "working",
            executionEvent: "working",
            deliveryState: "delivered_verified",
            wakeChannel: "desktop_app",
            receiptVerified: true,
            receiptDetail: "anchor_verified",
            resultText: "已核验阶段结果：\n1. 虚拟列表视口裁剪改为 O(log N) 索引查找，掉帧率由 18% 降至 0.4%。\n2. 保持原滚动锚点，刷新与展开详情均不抖动。\n3. 全部 680/820/920 窄宽中英文检查通过，零 Auto Layout 冲突。",
            resultVerification: .verified,
            verificationNote: nil,
            errorReason: nil,
            createdAt: nowTs - 95,
            updatedAt: nowTs - 18,
            archivedAt: nil,
            canPreciseJumpToTask: false
        )
        let env = ProcessInfo.processInfo.environment
        let useRealTasks = env["SYNAPSE_RENDER_REAL_TASKS"] == "1"
        let wantExpanded = includeExpanded
            || (env["SYNAPSE_RENDER_EXPANDED"] == "1")
            || (useRealTasks && env["SYNAPSE_RENDER_EXPANDED"] != "0")
        let wantDetail = includeExpanded || (env["SYNAPSE_RENDER_DETAIL"] == "1")
        let renderQuery = env["SYNAPSE_RENDER_QUERY"] ?? ""
        let loadedRealTasks: [DispatchTaskSummary] = useRealTasks ? DispatchTaskSummary.loadRecent(limit: Int.max) : []
        if !useRealTasks {
            ctrl.renderGroupModeOverride = "target"
        }

        let demoBridgeMixed = makeDemoHostBridgeSnapshotMixedStates()
        let demoBridgeAll = makeDemoHostBridgeSnapshotAllConnected()
        let demoBridgeLocalSubset = makeDemoHostBridgeSnapshotLocalSubset()
        let demoBridgeEmpty = makeDemoHostBridgeSnapshotEmpty()
        let demoBridgeSingle = makeDemoHostBridgeSnapshotSingle()

        let taskSizes: [(String, AppLang, NSSize)] = [
            ("zh-680", .zh, NSSize(width: 680, height: 760)),
            ("zh-820", .zh, NSSize(width: 820, height: 760)),
            ("zh-920", .zh, NSSize(width: 920, height: 760)),
            ("en-680", .en, NSSize(width: 680, height: 760)),
            ("en-820", .en, NSSize(width: 820, height: 760)),
            ("en-920", .en, NSSize(width: 920, height: 760)),
        ]
        let bridgeSizes: [(String, AppLang, CGFloat)] = [
            ("zh-680", .zh, 680),
            ("zh-820", .zh, 820),
            ("zh-920", .zh, 920),
            ("en-680", .en, 680),
            ("en-820", .en, 820),
            ("en-920", .en, 920),
        ]
        var activeCases: [RenderCase] = []
        if useRealTasks {
            for (tag, lang, sz) in taskSizes {
                activeCases.append(RenderCase(name: "tasks-\(tag).png", lang: lang, tab: .tasks, size: sz, forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false))
            }
            if wantExpanded {
                for (tag, lang, sz) in taskSizes {
                    activeCases.append(RenderCase(name: "tasks-\(tag)-expanded.png", lang: lang, tab: .tasks, size: sz, forceExpandGroups: true, forceExpandHistory: true, openFirstDetail: false))
                }
            }
            if wantDetail {
                for (tag, lang, sz) in taskSizes {
                    activeCases.append(RenderCase(name: "tasks-\(tag)-detail.png", lang: lang, tab: .tasks, size: sz, forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: true))
                }
            }
        } else {
            activeCases = baseCases
            if wantExpanded {
                for (tag, lang, sz) in taskSizes {
                    activeCases.append(RenderCase(name: "tasks-\(tag).png", lang: lang, tab: .tasks, size: sz, forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false))
                    activeCases.append(RenderCase(name: "tasks-\(tag)-expanded.png", lang: lang, tab: .tasks, size: sz, forceExpandGroups: true, forceExpandHistory: true, openFirstDetail: false))
                    activeCases.append(RenderCase(name: "tasks-\(tag)-detail.png", lang: lang, tab: .tasks, size: sz, forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: true))
                }
                for (tag, lang, w) in bridgeSizes {
                    activeCases.append(RenderCase(name: "bridge-\(tag)-collapsed.png", lang: lang, tab: .permissions, size: NSSize(width: w, height: 690), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .collapsedMixed))
                    activeCases.append(RenderCase(name: "bridge-\(tag)-expanded-mixed.png", lang: lang, tab: .permissions, size: NSSize(width: w, height: 820), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedMixed))
                    activeCases.append(RenderCase(name: "bridge-\(tag)-expanded-all.png", lang: lang, tab: .permissions, size: NSSize(width: w, height: 820), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedAll))
                    activeCases.append(RenderCase(name: "bridge-\(tag)-local-subset-expanded.png", lang: lang, tab: .permissions, size: NSSize(width: w, height: 760), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedLocalSubset))
                }
                // 本机部分宿主折叠态、0 宿主空态与单宿主中英文对照渲染图
                activeCases.append(RenderCase(name: "bridge-zh-820-local-subset-collapsed.png", lang: .zh, tab: .permissions, size: NSSize(width: 820, height: 690), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .collapsedLocalSubset))
                activeCases.append(RenderCase(name: "bridge-zh-820-empty-zero.png", lang: .zh, tab: .permissions, size: NSSize(width: 820, height: 700), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedEmptyZero))
                activeCases.append(RenderCase(name: "bridge-en-820-empty-zero.png", lang: .en, tab: .permissions, size: NSSize(width: 820, height: 700), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedEmptyZero))
                activeCases.append(RenderCase(name: "bridge-zh-820-single-host.png", lang: .zh, tab: .permissions, size: NSSize(width: 820, height: 720), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedSingle))
                activeCases.append(RenderCase(name: "bridge-en-820-single-host.png", lang: .en, tab: .permissions, size: NSSize(width: 820, height: 720), forceExpandGroups: false, forceExpandHistory: false, openFirstDetail: false, bridgeMode: .expandedSingle))
            }
        }

        let perms = Permissions.check(prompt: false)
        for item in activeCases {
            win.setContentSize(item.size)
            L10n.overrideLang = item.lang
            ctrl.renderForceExpandGroups = item.forceExpandGroups
            ctrl.renderForceExpandHistory = item.forceExpandHistory
            ctrl.selectTab(item.tab)
            ctrl.applyLocalization()
            ctrl.refreshRoutingTab()
            ctrl.refreshPermissionsTab(perms: perms)
            if item.tab == .permissions {
                switch item.bridgeMode {
                case .none:
                    break
                case .collapsedMixed:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeMixed, expanded: false)
                case .expandedMixed:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeMixed, expanded: true)
                case .expandedAll:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeAll, expanded: true)
                case .collapsedLocalSubset:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeLocalSubset, expanded: false)
                case .expandedLocalSubset:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeLocalSubset, expanded: true)
                case .expandedEmptyZero:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeEmpty, expanded: true)
                case .expandedSingle:
                    ctrl.setHostBridgeSnapshotForRender(demoBridgeSingle, expanded: true)
                }
                ctrl.permScrollView?.contentView.scroll(to: .zero)
                if let sv = ctrl.permScrollView {
                    sv.reflectScrolledClipView(sv.contentView)
                }
            }
            if item.tab == .tasks {
                let sourceTasks = useRealTasks ? loadedRealTasks : demoTasks
                ctrl.taskSearchQuery = renderQuery
                ctrl.taskSearchField?.stringValue = renderQuery
                ctrl.recentTasksCache = sourceTasks
                if item.openFirstDetail {
                    if useRealTasks, let firstOpen = sourceTasks.first(where: { !$0.isSynapseArchived }) {
                        ctrl.setTaskDetailForRender(nil, forKey: nil)
                        ctrl.toggleTaskDetail(task: firstOpen, synchronousForRender: true)
                    } else {
                        ctrl.setTaskDetailForRender(demoDetail, forKey: "task:\(demoDetail.taskId)")
                        ctrl.refreshTasksTab(tasks: sourceTasks, force: true)
                    }
                } else {
                    ctrl.setTaskDetailForRender(nil, forKey: nil)
                    ctrl.refreshTasksTab(tasks: sourceTasks, force: true)
                }
            }
            ctrl.synapseCanvas?.triggerBurst(agentId: "agy")
            root.layoutSubtreeIfNeeded()

            let bounds = root.bounds
            // 文档预览直接按三倍像素绘制 AppKit 视图，避免放大低分辨率缓存。布局验收图保留双倍像素。
            let scale: CGFloat = item.name.hasPrefix("console-zh-") ? 3 : 2
            let pw = Int(bounds.width * scale)
            let ph = Int(bounds.height * scale)
            guard let outRep = NSBitmapImageRep(
                bitmapDataPlanes: nil,
                pixelsWide: pw,
                pixelsHigh: ph,
                bitsPerSample: 8,
                samplesPerPixel: 4,
                hasAlpha: true,
                isPlanar: false,
                colorSpaceName: .deviceRGB,
                bytesPerRow: 0,
                bitsPerPixel: 0
            ) else { continue }
            outRep.size = bounds.size

            NSGraphicsContext.saveGraphicsState()
            if let ctx = NSGraphicsContext(bitmapImageRep: outRep) {
                NSGraphicsContext.current = ctx
                ctx.imageInterpolation = .high
                let rect = NSRect(origin: .zero, size: bounds.size)
                let clipPath = NSBezierPath(roundedRect: rect, xRadius: 12, yRadius: 12)
                clipPath.addClip()
                root.displayIgnoringOpacity(bounds, in: ctx)

                // 左上角三颗 macOS 交通灯按钮（AppKit 坐标系原点在左下角）
                let dotD: CGFloat = 12.0
                let dotY = bounds.height - 14.0 - dotD
                let lights: [(CGFloat, NSColor, NSColor)] = [
                    (14.0, NSColor(srgbRed: 1.00, green: 0.37, blue: 0.34, alpha: 1.0), NSColor(srgbRed: 0.88, green: 0.24, blue: 0.22, alpha: 0.9)),
                    (34.0, NSColor(srgbRed: 1.00, green: 0.74, blue: 0.18, alpha: 1.0), NSColor(srgbRed: 0.87, green: 0.61, blue: 0.10, alpha: 0.9)),
                    (54.0, NSColor(srgbRed: 0.16, green: 0.78, blue: 0.25, alpha: 1.0), NSColor(srgbRed: 0.10, green: 0.65, blue: 0.18, alpha: 0.9)),
                ]
                for (dx, fill, stroke) in lights {
                    let dotRect = NSRect(x: dx, y: dotY, width: dotD, height: dotD)
                    let p = NSBezierPath(ovalIn: dotRect)
                    fill.setFill()
                    p.fill()
                    stroke.setStroke()
                    p.lineWidth = 0.6
                    p.stroke()
                }

                // 细微窗口外框描边，贴合 macOS 深色窗口质感
                let borderPath = NSBezierPath(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), xRadius: 11.5, yRadius: 11.5)
                NSColor.white.withAlphaComponent(0.14).setStroke()
                borderPath.lineWidth = 1.0
                borderPath.stroke()
            }
            NSGraphicsContext.restoreGraphicsState()

            if let png = outRep.representation(using: .png, properties: [:]) {
                let path = (outDir as NSString).appendingPathComponent(item.name)
                try? png.write(to: URL(fileURLWithPath: path))
            }
        }
        return true
    }

    // MARK: - 构建原生侧边栏可拉伸可全屏窗口

    private func buildWindow() {
        let w = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 920, height: 690),
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        w.title = "Agent Synapse"
        w.titleVisibility = .hidden
        w.titlebarAppearsTransparent = true
        w.minSize = NSSize(width: 820, height: 630)
        w.isReleasedWhenClosed = false
        w.hidesOnDeactivate = false
        w.collectionBehavior = [.fullScreenPrimary]
        w.appearance = NSAppearance(named: .darkAqua)
        w.backgroundColor = bgMain
        w.delegate = self
        // 记住并固定窗口大小：下次启动沿用上次的尺寸与位置
        w.setFrameAutosaveName("AgentSynapseMainConsole")

        let root = NSView()
        root.wantsLayer = true
        root.layer?.backgroundColor = bgMain.cgColor
        w.contentView = root

        // 1. 左侧原生侧边栏（218px 固定宽度）
        let sidebar = buildSidebar()
        // 2. 竖向分割线
        let divider = NSView()
        divider.translatesAutoresizingMaskIntoConstraints = false
        divider.wantsLayer = true
        divider.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.08).cgColor

        // 3. 右侧响应式主内容区
        let detailPane = NSView()
        detailPane.translatesAutoresizingMaskIntoConstraints = false

        root.addSubview(sidebar)
        root.addSubview(divider)
        root.addSubview(detailPane)

        NSLayoutConstraint.activate([
            sidebar.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            sidebar.topAnchor.constraint(equalTo: root.topAnchor),
            sidebar.bottomAnchor.constraint(equalTo: root.bottomAnchor),
            sidebar.widthAnchor.constraint(equalToConstant: 218),

            divider.leadingAnchor.constraint(equalTo: sidebar.trailingAnchor),
            divider.topAnchor.constraint(equalTo: root.topAnchor),
            divider.bottomAnchor.constraint(equalTo: root.bottomAnchor),
            divider.widthAnchor.constraint(equalToConstant: 1),

            detailPane.leadingAnchor.constraint(equalTo: divider.trailingAnchor),
            detailPane.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            detailPane.topAnchor.constraint(equalTo: root.topAnchor),
            detailPane.bottomAnchor.constraint(equalTo: root.bottomAnchor),
        ])

        // 右侧顶部页头栏（支持拖拽移动窗口 + 双击铺满全屏）
        let headerBar = WindowHeaderDragView()
        headerBar.translatesAutoresizingMaskIntoConstraints = false
        detailPane.addSubview(headerBar)

        let pTitle = makeLabel("", size: 19, weight: .bold)
        pageTitleLabel = pTitle

        let pill = makeLabel("", size: 11.5, weight: .semibold, color: accentGreen)
        pill.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        statusPill = pill

        let langPop = NSPopUpButton(frame: .zero, pullsDown: false)
        langPop.translatesAutoresizingMaskIntoConstraints = false
        langPop.target = self
        langPop.action = #selector(handleLanguagePopupChanged(_:))
        languagePopup = langPop

        let pin = NSButton(title: "", target: self, action: #selector(handleTogglePin))
        pin.translatesAutoresizingMaskIntoConstraints = false
        pin.bezelStyle = .rounded
        pin.setButtonType(.pushOnPushOff)
        pinButton = pin

        headerBar.addSubview(pTitle)
        headerBar.addSubview(pill)
        headerBar.addSubview(langPop)
        headerBar.addSubview(pin)

        let headerHairline = NSView()
        headerHairline.translatesAutoresizingMaskIntoConstraints = false
        headerHairline.wantsLayer = true
        headerHairline.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.07).cgColor
        detailPane.addSubview(headerHairline)

        // 右侧页面容器（填满剩余空间，随窗口拉伸和全屏自然扩展）
        let contentHost = NSView()
        contentHost.translatesAutoresizingMaskIntoConstraints = false
        detailPane.addSubview(contentHost)

        NSLayoutConstraint.activate([
            headerBar.topAnchor.constraint(equalTo: detailPane.topAnchor),
            headerBar.leadingAnchor.constraint(equalTo: detailPane.leadingAnchor, constant: 22),
            headerBar.trailingAnchor.constraint(equalTo: detailPane.trailingAnchor, constant: -22),
            headerBar.heightAnchor.constraint(equalToConstant: 56),

            pTitle.leadingAnchor.constraint(equalTo: headerBar.leadingAnchor),
            pTitle.centerYAnchor.constraint(equalTo: headerBar.centerYAnchor, constant: 6),

            pill.leadingAnchor.constraint(equalTo: pTitle.trailingAnchor, constant: 14),
            pill.centerYAnchor.constraint(equalTo: pTitle.centerYAnchor),
            pill.trailingAnchor.constraint(lessThanOrEqualTo: langPop.leadingAnchor, constant: -12),

            pin.trailingAnchor.constraint(equalTo: headerBar.trailingAnchor),
            pin.centerYAnchor.constraint(equalTo: pTitle.centerYAnchor),
            pin.widthAnchor.constraint(greaterThanOrEqualToConstant: 66),

            langPop.trailingAnchor.constraint(equalTo: pin.leadingAnchor, constant: -8),
            langPop.centerYAnchor.constraint(equalTo: pTitle.centerYAnchor),
            langPop.widthAnchor.constraint(greaterThanOrEqualToConstant: 96),

            headerHairline.topAnchor.constraint(equalTo: headerBar.bottomAnchor, constant: 4),
            headerHairline.leadingAnchor.constraint(equalTo: detailPane.leadingAnchor),
            headerHairline.trailingAnchor.constraint(equalTo: detailPane.trailingAnchor),
            headerHairline.heightAnchor.constraint(equalToConstant: 1),

            contentHost.topAnchor.constraint(equalTo: headerHairline.bottomAnchor, constant: 16),
            contentHost.leadingAnchor.constraint(equalTo: detailPane.leadingAnchor, constant: 22),
            contentHost.trailingAnchor.constraint(equalTo: detailPane.trailingAnchor, constant: -22),
            contentHost.bottomAnchor.constraint(equalTo: detailPane.bottomAnchor, constant: -18),
        ])

        let routingView = buildRoutingTab()
        let tasksView = buildTasksTab()
        let permsView = buildPermissionsTab()
        tabViews = [routingView, tasksView, permsView]

        for page in tabViews {
            page.translatesAutoresizingMaskIntoConstraints = false
            page.isHidden = true
            contentHost.addSubview(page)
            NSLayoutConstraint.activate([
                page.topAnchor.constraint(equalTo: contentHost.topAnchor),
                page.bottomAnchor.constraint(equalTo: contentHost.bottomAnchor),
                page.leadingAnchor.constraint(equalTo: contentHost.leadingAnchor),
                page.trailingAnchor.constraint(equalTo: contentHost.trailingAnchor),
            ])
        }

        window = w
        if localeObserver == nil {
            localeObserver = NotificationCenter.default.addObserver(
                forName: NSLocale.currentLocaleDidChangeNotification,
                object: nil,
                queue: .main
            ) { [weak self] _ in
                self?.handleExternalLanguageChange()
            }
        }
    }

    private func handleExternalLanguageChange() {
        lastTransientHint = nil
        if let fb = hostBridgeFeedback {
            permHintLabel?.stringValue = L10n.t(fb.zh, fb.en)
            permHintLabel?.textColor = fb.isWarning ? accentAmber : accentGreen
        } else {
            permHintLabel?.stringValue = ""
        }
        applyLocalization()
        refreshRoutingTab()
        refreshTasksTab(tasks: recentTasksCache, force: true)
        onLanguageChanged?()
    }

    private func buildSidebar() -> NSView {
        let side = NSView()
        side.translatesAutoresizingMaskIntoConstraints = false
        side.wantsLayer = true
        side.layer?.backgroundColor = bgSidebar.cgColor

        // 侧边栏顶部标题拖拽区（支持拖拽移动 + 双击铺满全屏）
        let sideDragStrip = WindowHeaderDragView()
        sideDragStrip.translatesAutoresizingMaskIntoConstraints = false
        side.addSubview(sideDragStrip)
        NSLayoutConstraint.activate([
            sideDragStrip.topAnchor.constraint(equalTo: side.topAnchor),
            sideDragStrip.leadingAnchor.constraint(equalTo: side.leadingAnchor),
            sideDragStrip.trailingAnchor.constraint(equalTo: side.trailingAnchor),
            sideDragStrip.heightAnchor.constraint(equalToConstant: 36),
        ])

        // 品牌头（避开左上角红黄绿窗口按钮）
        let appIcon = NSImageView()
        appIcon.translatesAutoresizingMaskIntoConstraints = false
        let resolvedIcon: NSImage? = {
            if let icns = Bundle.main.path(forResource: "AppIcon", ofType: "icns"),
               let img = NSImage(contentsOfFile: icns) {
                return img
            }
            let fallbackPath = "/Applications/AgentSynapse.app/Contents/Resources/AppIcon.icns"
            if let img = NSImage(contentsOfFile: fallbackPath) {
                return img
            }
            return NSImage(named: NSImage.applicationIconName)
        }()
        appIcon.image = resolvedIcon
        appIcon.imageScaling = .scaleProportionallyUpOrDown

        let brand = makeLabel("Agent Synapse", size: 15, weight: .bold)
        let sub = makeLabel("", size: 10.5, color: NSColor.white.withAlphaComponent(0.5))
        sidebarSubtitleLabel = sub

        let secLabel = makeLabel("", size: 10.5, weight: .semibold, color: NSColor.white.withAlphaComponent(0.42))
        sidebarSectionLabel = secLabel

        let navRouting = SidebarNavButton(tab: .routing, symbolName: "point.3.connected.trianglepath.dotted")
        let navTasks = SidebarNavButton(tab: .tasks, symbolName: "waveform.path.ecg")
        let navPerms = SidebarNavButton(tab: .permissions, symbolName: "checkmark.shield")
        for btn in [navRouting, navTasks, navPerms] {
            btn.onSelect = { [weak self] tab in
                self?.selectTab(tab)
                self?.refreshAll()
            }
            navButtons[btn.tab] = btn
        }

        let navStack = NSStackView(views: [navRouting, navTasks, navPerms])
        navStack.translatesAutoresizingMaskIntoConstraints = false
        navStack.orientation = .vertical
        navStack.alignment = .leading
        navStack.spacing = 4
        for btn in [navRouting, navTasks, navPerms] {
            btn.widthAnchor.constraint(equalTo: navStack.widthAnchor).isActive = true
        }

        for v in [appIcon, brand, sub, secLabel, navStack] {
            side.addSubview(v)
        }

        NSLayoutConstraint.activate([
            appIcon.topAnchor.constraint(equalTo: side.topAnchor, constant: 42),
            appIcon.leadingAnchor.constraint(equalTo: side.leadingAnchor, constant: 16),
            appIcon.widthAnchor.constraint(equalToConstant: 32),
            appIcon.heightAnchor.constraint(equalToConstant: 32),

            brand.topAnchor.constraint(equalTo: appIcon.topAnchor, constant: -1),
            brand.leadingAnchor.constraint(equalTo: appIcon.trailingAnchor, constant: 10),
            brand.trailingAnchor.constraint(equalTo: side.trailingAnchor, constant: -12),

            sub.topAnchor.constraint(equalTo: brand.bottomAnchor, constant: 2),
            sub.leadingAnchor.constraint(equalTo: brand.leadingAnchor),
            sub.trailingAnchor.constraint(equalTo: brand.trailingAnchor),

            secLabel.topAnchor.constraint(equalTo: appIcon.bottomAnchor, constant: 22),
            secLabel.leadingAnchor.constraint(equalTo: side.leadingAnchor, constant: 18),
            secLabel.trailingAnchor.constraint(equalTo: side.trailingAnchor, constant: -14),

            navStack.topAnchor.constraint(equalTo: secLabel.bottomAnchor, constant: 8),
            navStack.leadingAnchor.constraint(equalTo: side.leadingAnchor, constant: 10),
            navStack.trailingAnchor.constraint(equalTo: side.trailingAnchor, constant: -10),
        ])

        return side
    }

    // MARK: - Tab 1: 神经突触与路由（Hero 突触画布 + 单节点精简配置卡 + 底部极简策略条）

    private func buildRoutingTab() -> NSView {
        let container = NSView()

        // 1. Hero 交互式神经突触画布（占据页面主体，拉伸/全屏时自由舒展，实时预览当前草稿）
        let canvas = SynapseCanvasView()
        canvas.translatesAutoresizingMaskIntoConstraints = false
        canvas.selectedAgentId = selectedAgentId
        canvas.setContentHuggingPriority(.defaultLow, for: .vertical)
        canvas.modeProvider = { [weak self] agentId in
            self?.draftMode(for: agentId) ?? SynapseConfigStore.currentMode(for: agentId)
        }
        canvas.appProvider = { [weak self] agentId in
            self?.draftApp(for: agentId) ?? SynapseConfigStore.currentApp(for: agentId)
        }
        canvas.terminalProvider = { [weak self] agentId in
            self?.draftTerminal(for: agentId) ?? SynapseConfigStore.currentTerminal(for: agentId)
        }
        canvas.disabledAgentsProvider = { [weak self] in
            self?.draftDisabledAgents ?? SynapseConfigStore.disabledAgents()
        }
        canvas.onSelectAgent = { [weak self] agentId in
            self?.selectAgent(agentId, fireBurst: false)
        }
        canvas.onCycleAgentMode = { [weak self] agentId in
            guard let self else { return }
            self.ensureDraftLoaded()
            let order = SynapseConfigStore.availableModes(for: agentId)
            guard !order.isEmpty else { return }
            let cur = self.draftMode(for: agentId)
            let idx = order.firstIndex(of: cur) ?? 0
            let next = order[(idx + 1) % order.count]
            self.draftModes[agentId] = next
            self.recomputeDraftDirty()
            self.lastTransientHint = nil
            self.selectAgent(agentId, fireBurst: true)
            self.refreshRoutingTab()
        }
        synapseCanvas = canvas

        // 2. 单选中 Agent 配置卡片（点击上方任意突触节点即联动切换本卡，不堆叠 4 份重复表单）
        let card = makeCard()
        inspectorCard = card

        let badge = AgentBadgeView()
        badge.translatesAutoresizingMaskIntoConstraints = false
        inspectorBadge = badge

        let iTitle = makeLabel("Antigravity", size: 15, weight: .bold)
        inspectorTitleLabel = iTitle

        let iSub = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.58))
        inspectorSubLabel = iSub

        let savedHint = makeLabel("", size: 11, color: accentGreen.withAlphaComponent(0.9))
        savedHint.alignment = .right
        savedHint.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        configSavedHint = savedHint

        let disableBtn = NSButton(title: "", target: self, action: #selector(handleDisableSelectedAgent))
        disableBtn.translatesAutoresizingMaskIntoConstraints = false
        disableBtn.bezelStyle = .rounded
        disableBtn.controlSize = .small
        disableAgentButton = disableBtn

        let rmMCPBtn = NSButton(title: "", target: self, action: #selector(handleRemoveSelectedAgentMCP))
        rmMCPBtn.translatesAutoresizingMaskIntoConstraints = false
        rmMCPBtn.bezelStyle = .rounded
        rmMCPBtn.controlSize = .small
        removeMCPButton = rmMCPBtn

        let rowDivider = NSView()
        rowDivider.translatesAutoresizingMaskIntoConstraints = false
        rowDivider.wantsLayer = true
        rowDivider.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.07).cgColor

        let modeCap = makeLabel("", size: 12.5, weight: .medium, color: NSColor.white.withAlphaComponent(0.84))
        inspectorModeCaption = modeCap

        let modeSeg = NSSegmentedControl(labels: ["", "", "", ""], trackingMode: .selectOne, target: self, action: #selector(handleSelectedAgentModeChanged(_:)))
        modeSeg.translatesAutoresizingMaskIntoConstraints = false
        modeSeg.segmentStyle = .rounded
        inspectorModeControl = modeSeg

        // 动态绑定行：原窗口 App 时选桌面 App；ACP 协议时填 ACP Server 命令；CLI/通知时弱化
        let appRow = NSView()
        appRow.translatesAutoresizingMaskIntoConstraints = false
        inspectorAppRow = appRow

        let appCap = makeLabel("", size: 12.5, weight: .medium, color: NSColor.white.withAlphaComponent(0.84))
        inspectorAppCaption = appCap

        let appPopup = NSPopUpButton(frame: .zero, pullsDown: false)
        appPopup.translatesAutoresizingMaskIntoConstraints = false
        appPopup.target = self
        appPopup.action = #selector(handleSelectedAgentAppChanged(_:))
        inspectorAppPopup = appPopup

        let sidecar = NSButton(title: "", target: self, action: #selector(handleAppDelivery))
        sidecar.translatesAutoresizingMaskIntoConstraints = false
        sidecar.controlSize = .small
        sidecar.bezelStyle = .rounded
        sidecar.isHidden = true
        sidecarButton = sidecar

        let acpField = NSTextField()
        acpField.translatesAutoresizingMaskIntoConstraints = false
        acpField.isEditable = true
        acpField.isBezeled = true
        acpField.bezelStyle = .roundedBezel
        acpField.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
        acpField.target = self
        acpField.action = #selector(handleSelectedAgentACPChanged(_:))
        acpField.isHidden = true
        inspectorACPField = acpField

        let infoLbl = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.62))
        infoLbl.alignment = .right
        infoLbl.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        infoLbl.isHidden = true
        inspectorInfoLabel = infoLbl

        appRow.addSubview(appCap)
        appRow.addSubview(appPopup)
        appRow.addSubview(sidecar)
        appRow.addSubview(acpField)
        appRow.addSubview(infoLbl)
        NSLayoutConstraint.activate([
            appRow.heightAnchor.constraint(equalToConstant: 30),
            appCap.leadingAnchor.constraint(equalTo: appRow.leadingAnchor),
            appCap.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
            appPopup.trailingAnchor.constraint(equalTo: appRow.trailingAnchor),
            appPopup.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
            appPopup.widthAnchor.constraint(equalToConstant: 230),
            sidecar.trailingAnchor.constraint(equalTo: appPopup.leadingAnchor, constant: -8),
            sidecar.centerYAnchor.constraint(equalTo: appPopup.centerYAnchor),
            acpField.trailingAnchor.constraint(equalTo: appRow.trailingAnchor),
            acpField.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
            acpField.widthAnchor.constraint(equalToConstant: 310),
            infoLbl.trailingAnchor.constraint(equalTo: appRow.trailingAnchor),
            infoLbl.leadingAnchor.constraint(greaterThanOrEqualTo: appCap.trailingAnchor, constant: 12),
            infoLbl.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
        ])

        for sub in [badge, iTitle, iSub, savedHint, rmMCPBtn, disableBtn, rowDivider, modeCap, modeSeg, appRow] {
            card.addSubview(sub)
        }

        NSLayoutConstraint.activate([
            card.heightAnchor.constraint(equalToConstant: 146),

            badge.topAnchor.constraint(equalTo: card.topAnchor, constant: 12),
            badge.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 16),
            badge.widthAnchor.constraint(equalToConstant: 34),
            badge.heightAnchor.constraint(equalToConstant: 34),

            iTitle.topAnchor.constraint(equalTo: card.topAnchor, constant: 11),
            iTitle.leadingAnchor.constraint(equalTo: badge.trailingAnchor, constant: 11),

            iSub.topAnchor.constraint(equalTo: iTitle.bottomAnchor, constant: 2),
            iSub.leadingAnchor.constraint(equalTo: iTitle.leadingAnchor),
            iSub.trailingAnchor.constraint(lessThanOrEqualTo: savedHint.leadingAnchor, constant: -10),

            disableBtn.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -16),
            disableBtn.centerYAnchor.constraint(equalTo: badge.centerYAnchor),

            rmMCPBtn.trailingAnchor.constraint(equalTo: disableBtn.leadingAnchor, constant: -6),
            rmMCPBtn.centerYAnchor.constraint(equalTo: badge.centerYAnchor),

            savedHint.trailingAnchor.constraint(equalTo: rmMCPBtn.leadingAnchor, constant: -10),
            savedHint.centerYAnchor.constraint(equalTo: badge.centerYAnchor),

            rowDivider.topAnchor.constraint(equalTo: badge.bottomAnchor, constant: 12),
            rowDivider.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 16),
            rowDivider.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -16),
            rowDivider.heightAnchor.constraint(equalToConstant: 1),

            modeCap.topAnchor.constraint(equalTo: rowDivider.bottomAnchor, constant: 14),
            modeCap.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 16),

            modeSeg.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -16),
            modeSeg.centerYAnchor.constraint(equalTo: modeCap.centerYAnchor),

            appRow.topAnchor.constraint(equalTo: modeCap.bottomAnchor, constant: 12),
            appRow.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 16),
            appRow.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -16),
        ])

        // 3. 底部极简全局策略与防打扰栏
        let footerCard = makeCard()
        let pCap = makeLabel("", size: 12, weight: .semibold, color: NSColor.white.withAlphaComponent(0.82))
        presetCaptionLabel = pCap

        let pSeg = NSSegmentedControl(labels: ["", "", ""], trackingMode: .selectOne, target: self, action: #selector(handlePresetChanged(_:)))
        pSeg.translatesAutoresizingMaskIntoConstraints = false
        pSeg.segmentStyle = .rounded
        presetControl = pSeg

        let minLbl = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.76))
        minIdleTitleLabel = minLbl
        let minVal = makeLabel("2.0s", size: 12, weight: .semibold, color: accentGreen)
        minIdleValueLabel = minVal
        let minStep = NSStepper()
        minStep.translatesAutoresizingMaskIntoConstraints = false
        minStep.minValue = 0.5
        minStep.maxValue = 30.0
        minStep.increment = 0.5
        minStep.valueWraps = false
        minStep.target = self
        minStep.action = #selector(handleIdleStepperChanged)
        minIdleStepper = minStep

        let idleLive = makeLabel("", size: 11, color: accentCyan)
        liveIdleLabel = idleLive

        let copyMCPBtn = NSButton(title: "", target: self, action: #selector(handleCopyMCPSnippet))
        copyMCPBtn.translatesAutoresizingMaskIntoConstraints = false
        copyMCPBtn.bezelStyle = .rounded
        copyMCPButton = copyMCPBtn

        let openCfgBtn = NSButton(title: "", target: self, action: #selector(handleRevealConfig))
        openCfgBtn.translatesAutoresizingMaskIntoConstraints = false
        openCfgBtn.bezelStyle = .rounded
        openCfgButton = openCfgBtn

        for sub in [pCap, pSeg, minLbl, minVal, minStep, idleLive, copyMCPBtn, openCfgBtn] {
            footerCard.addSubview(sub)
        }

        NSLayoutConstraint.activate([
            footerCard.heightAnchor.constraint(equalToConstant: 82),

            pCap.topAnchor.constraint(equalTo: footerCard.topAnchor, constant: 13),
            pCap.leadingAnchor.constraint(equalTo: footerCard.leadingAnchor, constant: 16),

            pSeg.trailingAnchor.constraint(equalTo: footerCard.trailingAnchor, constant: -16),
            pSeg.centerYAnchor.constraint(equalTo: pCap.centerYAnchor),
            pSeg.widthAnchor.constraint(greaterThanOrEqualToConstant: 280),

            minLbl.leadingAnchor.constraint(equalTo: footerCard.leadingAnchor, constant: 16),
            minLbl.bottomAnchor.constraint(equalTo: footerCard.bottomAnchor, constant: -13),

            minVal.leadingAnchor.constraint(equalTo: minLbl.trailingAnchor, constant: 4),
            minVal.centerYAnchor.constraint(equalTo: minLbl.centerYAnchor),
            minVal.widthAnchor.constraint(greaterThanOrEqualToConstant: 36),

            minStep.leadingAnchor.constraint(equalTo: minVal.trailingAnchor, constant: 4),
            minStep.centerYAnchor.constraint(equalTo: minLbl.centerYAnchor),

            idleLive.leadingAnchor.constraint(equalTo: minStep.trailingAnchor, constant: 14),
            idleLive.centerYAnchor.constraint(equalTo: minLbl.centerYAnchor),

            openCfgBtn.trailingAnchor.constraint(equalTo: footerCard.trailingAnchor, constant: -16),
            openCfgBtn.centerYAnchor.constraint(equalTo: minLbl.centerYAnchor),

            copyMCPBtn.trailingAnchor.constraint(equalTo: openCfgBtn.leadingAnchor, constant: -8),
            copyMCPBtn.centerYAnchor.constraint(equalTo: minLbl.centerYAnchor),
        ])

        // 4. 底部显式保存操作条（修改后需点击「保存配置」才落盘，支持一键「还原」）
        let saveBar = NSView()
        saveBar.translatesAutoresizingMaskIntoConstraints = false

        let saveHint = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.58))
        saveHint.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        saveBarHintLabel = saveHint

        let revertBtn = NSButton(title: "", target: self, action: #selector(handleRevertConfig))
        revertBtn.translatesAutoresizingMaskIntoConstraints = false
        revertBtn.bezelStyle = .rounded
        revertConfigButton = revertBtn

        let saveBtn = NSButton(title: "", target: self, action: #selector(handleSaveConfig))
        saveBtn.translatesAutoresizingMaskIntoConstraints = false
        saveBtn.bezelStyle = .rounded
        saveBtn.contentTintColor = .white
        saveBtn.keyEquivalent = "s"
        saveBtn.keyEquivalentModifierMask = [.command]
        saveConfigButton = saveBtn

        for sub in [saveHint, revertBtn, saveBtn] {
            saveBar.addSubview(sub)
        }
        NSLayoutConstraint.activate([
            saveBar.heightAnchor.constraint(equalToConstant: 32),
            saveHint.leadingAnchor.constraint(equalTo: saveBar.leadingAnchor, constant: 4),
            saveHint.centerYAnchor.constraint(equalTo: saveBar.centerYAnchor),
            saveHint.trailingAnchor.constraint(lessThanOrEqualTo: revertBtn.leadingAnchor, constant: -12),
            saveBtn.trailingAnchor.constraint(equalTo: saveBar.trailingAnchor),
            saveBtn.centerYAnchor.constraint(equalTo: saveBar.centerYAnchor),
            saveBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 92),
            revertBtn.trailingAnchor.constraint(equalTo: saveBtn.leadingAnchor, constant: -8),
            revertBtn.centerYAnchor.constraint(equalTo: saveBar.centerYAnchor),
            revertBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 68),
        ])

        // 1.5 已禁用 Agent 恢复胶囊条（无禁用节点时高度为 0 自动隐藏，不占空间）
        let disabledStrip = NSView()
        disabledStrip.translatesAutoresizingMaskIntoConstraints = false
        disabledStrip.isHidden = true
        disabledStripContainer = disabledStrip

        let stripStack = NSStackView()
        stripStack.translatesAutoresizingMaskIntoConstraints = false
        stripStack.orientation = .horizontal
        stripStack.alignment = .centerY
        stripStack.spacing = 6
        disabledStrip.addSubview(stripStack)
        disabledStripStack = stripStack
        NSLayoutConstraint.activate([
            stripStack.leadingAnchor.constraint(equalTo: disabledStrip.leadingAnchor, constant: 2),
            stripStack.trailingAnchor.constraint(lessThanOrEqualTo: disabledStrip.trailingAnchor, constant: -2),
            stripStack.centerYAnchor.constraint(equalTo: disabledStrip.centerYAnchor),
        ])

        for sub in [canvas, disabledStrip, card, footerCard, saveBar] {
            container.addSubview(sub)
        }

        let stripH = disabledStrip.heightAnchor.constraint(equalToConstant: 0)
        disabledStripHeightConstraint = stripH
        let stripTop = disabledStrip.topAnchor.constraint(equalTo: canvas.bottomAnchor, constant: 0)
        disabledStripTopConstraint = stripTop

        NSLayoutConstraint.activate([
            canvas.topAnchor.constraint(equalTo: container.topAnchor),
            canvas.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            canvas.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            canvas.heightAnchor.constraint(greaterThanOrEqualToConstant: 230),

            stripTop,
            disabledStrip.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            disabledStrip.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            stripH,

            card.topAnchor.constraint(equalTo: disabledStrip.bottomAnchor, constant: 10),
            card.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            card.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            footerCard.topAnchor.constraint(equalTo: card.bottomAnchor, constant: 10),
            footerCard.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            footerCard.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            saveBar.topAnchor.constraint(equalTo: footerCard.bottomAnchor, constant: 10),
            saveBar.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            saveBar.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            saveBar.bottomAnchor.constraint(equalTo: container.bottomAnchor),
        ])

        return container
    }

    // MARK: - Tab 2: 任务监控台（未归档/已归档 + 3 种规范分组 + 轻量状态筛选 + 默认最近 3 条 + 原位只读详情）

    private func buildTasksTab() -> NSView {
        let container = NSView()

        let topBar = NSView()
        topBar.translatesAutoresizingMaskIntoConstraints = false

        let scopeSeg = NSSegmentedControl(labels: ["", ""], trackingMode: .selectOne, target: self, action: #selector(handleTaskScopeChanged(_:)))
        scopeSeg.translatesAutoresizingMaskIntoConstraints = false
        scopeSeg.segmentStyle = .rounded
        scopeSeg.controlSize = .small
        scopeSeg.font = .systemFont(ofSize: 11.5, weight: .medium)
        scopeSeg.segmentDistribution = .fit
        scopeSeg.selectedSegment = 0
        scopeSeg.selectedSegmentBezelColor = modeControlBezel("app")
        taskScopeControl = scopeSeg

        let groupCap = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.62))
        groupCap.setContentCompressionResistancePriority(.required, for: .horizontal)
        taskGroupCaption = groupCap

        let groupPop = NSPopUpButton(frame: .zero, pullsDown: false)
        groupPop.translatesAutoresizingMaskIntoConstraints = false
        groupPop.controlSize = .small
        groupPop.font = .systemFont(ofSize: 11.5)
        groupPop.target = self
        groupPop.action = #selector(handleTaskGroupChanged(_:))
        taskGroupPopup = groupPop

        let readBtn = MonitorReadButton(title: "", target: self, action: #selector(handleMonitorRead(_:)))
        readBtn.identifier = NSUserInterfaceItemIdentifier("monitor-read-all")
        readBtn.translatesAutoresizingMaskIntoConstraints = false
        readBtn.bezelStyle = .rounded
        readBtn.controlSize = .small
        readBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        markAllReadButton = readBtn

        let clearBtn = NSButton(title: "", target: self, action: #selector(handleTaskBulkArchiveOrPurge))
        clearBtn.translatesAutoresizingMaskIntoConstraints = false
        clearBtn.bezelStyle = .rounded
        clearBtn.controlSize = .small
        taskClearButton = clearBtn

        let openDirBtn = NSButton(title: "", target: self, action: #selector(handleOpenDispatchesDir))
        openDirBtn.translatesAutoresizingMaskIntoConstraints = false
        openDirBtn.bezelStyle = .rounded
        openDirBtn.controlSize = .small
        openDirButton = openDirBtn

        let refreshBtn = NSButton(title: "", target: self, action: #selector(handleManualRefresh))
        refreshBtn.translatesAutoresizingMaskIntoConstraints = false
        refreshBtn.bezelStyle = .rounded
        refreshBtn.controlSize = .small
        taskRefreshButton = refreshBtn

        let filterBar = NSView()
        filterBar.translatesAutoresizingMaskIntoConstraints = false

        let summaryBar = NSView()
        summaryBar.translatesAutoresizingMaskIntoConstraints = false

        for sub in [scopeSeg, clearBtn, openDirBtn, refreshBtn] { topBar.addSubview(sub) }
        for sub in [groupCap, groupPop, readBtn] { filterBar.addSubview(sub) }

        // 保证 680 窄窗下中英文范围计数、状态筛选与顶部操作按钮完整展示、不被截断
        scopeSeg.setContentCompressionResistancePriority(.required, for: .horizontal)
        clearBtn.setContentCompressionResistancePriority(.defaultHigh, for: .horizontal)
        openDirBtn.setContentCompressionResistancePriority(.defaultHigh, for: .horizontal)
        refreshBtn.setContentCompressionResistancePriority(.defaultHigh, for: .horizontal)
        groupPop.setContentCompressionResistancePriority(.defaultHigh, for: .horizontal)

        let summary = makeLabel("", size: 11.4, weight: .medium, color: NSColor.white.withAlphaComponent(0.72))
        summary.maximumNumberOfLines = 1
        summary.lineBreakMode = .byTruncatingTail
        summary.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        taskSummaryLabel = summary

        let statusSeg = NSSegmentedControl(labels: ["", "", ""], trackingMode: .selectOne, target: self, action: #selector(handleTaskStatusFilterChanged(_:)))
        statusSeg.translatesAutoresizingMaskIntoConstraints = false
        statusSeg.segmentStyle = .rounded
        statusSeg.controlSize = .small
        statusSeg.font = .systemFont(ofSize: 11.0, weight: .medium)
        statusSeg.segmentDistribution = .fit
        statusSeg.selectedSegment = 0
        statusSeg.selectedSegmentBezelColor = modeControlBezel("app")
        statusSeg.setContentCompressionResistancePriority(.required, for: .horizontal)
        statusSeg.setContentHuggingPriority(.required, for: .horizontal)
        taskStatusFilterControl = statusSeg

        summaryBar.addSubview(summary)
        summaryBar.addSubview(statusSeg)

        // 暗黑胶囊搜索框（去掉系统蓝色外发光焦框，与页面黑曜石卡片风格统一）
        let searchBox = NSView()
        searchBox.translatesAutoresizingMaskIntoConstraints = false
        searchBox.wantsLayer = true
        searchBox.layer?.cornerRadius = 8
        searchBox.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.055).cgColor
        searchBox.layer?.borderColor = NSColor.white.withAlphaComponent(0.11).cgColor
        searchBox.layer?.borderWidth = 0.85

        let searchIcon = NSImageView()
        searchIcon.translatesAutoresizingMaskIntoConstraints = false
        let iconCfg = NSImage.SymbolConfiguration(pointSize: 11.5, weight: .medium)
        searchIcon.image = NSImage(systemSymbolName: "magnifyingglass", accessibilityDescription: nil)?.withSymbolConfiguration(iconCfg)
        searchIcon.contentTintColor = NSColor.white.withAlphaComponent(0.45)

        let search = NSSearchField()
        search.translatesAutoresizingMaskIntoConstraints = false
        search.sendsSearchStringImmediately = true
        search.sendsWholeSearchString = false
        search.controlSize = .small
        search.isBezeled = false
        search.isBordered = false
        search.drawsBackground = false
        search.focusRingType = .none
        search.font = .systemFont(ofSize: 12)
        search.textColor = .white
        // 去掉无边框 NSSearchField 自带放大镜（AppKit 无边框时不会给自带图标留左边距，会与文字重叠），改由左侧独立图标布局
        (search.cell as? NSSearchFieldCell)?.searchButtonCell = nil
        search.target = self
        search.action = #selector(handleTaskSearchChanged(_:))
        search.placeholderString = L10n.t("搜索关键词", "Search")
        taskSearchField = search
        searchBox.addSubview(searchIcon)
        searchBox.addSubview(search)
        NSLayoutConstraint.activate([
            searchIcon.leadingAnchor.constraint(equalTo: searchBox.leadingAnchor, constant: 9),
            searchIcon.centerYAnchor.constraint(equalTo: searchBox.centerYAnchor),
            searchIcon.widthAnchor.constraint(equalToConstant: 13),
            searchIcon.heightAnchor.constraint(equalToConstant: 13),
            search.leadingAnchor.constraint(equalTo: searchIcon.trailingAnchor, constant: 6),
            search.trailingAnchor.constraint(equalTo: searchBox.trailingAnchor, constant: -6),
            search.centerYAnchor.constraint(equalTo: searchBox.centerYAnchor),
        ])

        let scroll = NSScrollView()
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        taskScrollView = scroll

        let doc = FlippedView()
        doc.translatesAutoresizingMaskIntoConstraints = false
        scroll.documentView = doc

        let stack = NSStackView()
        stack.translatesAutoresizingMaskIntoConstraints = false
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        doc.addSubview(stack)
        taskStackView = stack

        filterBar.addSubview(searchBox)
        container.addSubview(topBar)
        container.addSubview(filterBar)
        container.addSubview(summaryBar)
        container.addSubview(scroll)

        NSLayoutConstraint.activate([
            topBar.topAnchor.constraint(equalTo: container.topAnchor),
            topBar.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            topBar.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            topBar.heightAnchor.constraint(equalToConstant: 28),

            scopeSeg.leadingAnchor.constraint(equalTo: topBar.leadingAnchor),
            scopeSeg.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),
            scopeSeg.trailingAnchor.constraint(lessThanOrEqualTo: clearBtn.leadingAnchor, constant: -8),

            refreshBtn.trailingAnchor.constraint(equalTo: topBar.trailingAnchor),
            refreshBtn.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            openDirBtn.trailingAnchor.constraint(equalTo: refreshBtn.leadingAnchor, constant: -6),
            openDirBtn.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            clearBtn.trailingAnchor.constraint(equalTo: openDirBtn.leadingAnchor, constant: -6),
            clearBtn.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            filterBar.topAnchor.constraint(equalTo: topBar.bottomAnchor, constant: 8),
            filterBar.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            filterBar.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            filterBar.heightAnchor.constraint(equalToConstant: 28),

            groupCap.leadingAnchor.constraint(equalTo: filterBar.leadingAnchor, constant: 2),
            groupCap.centerYAnchor.constraint(equalTo: filterBar.centerYAnchor),

            groupPop.leadingAnchor.constraint(equalTo: groupCap.trailingAnchor, constant: 6),
            groupPop.centerYAnchor.constraint(equalTo: filterBar.centerYAnchor),
            groupPop.widthAnchor.constraint(greaterThanOrEqualToConstant: 100),

            searchBox.leadingAnchor.constraint(equalTo: groupPop.trailingAnchor, constant: 10),
            searchBox.trailingAnchor.constraint(equalTo: readBtn.leadingAnchor, constant: -8),
            searchBox.centerYAnchor.constraint(equalTo: filterBar.centerYAnchor),
            searchBox.widthAnchor.constraint(greaterThanOrEqualToConstant: 78),
            searchBox.heightAnchor.constraint(equalToConstant: 26),
            readBtn.trailingAnchor.constraint(equalTo: filterBar.trailingAnchor),
            readBtn.centerYAnchor.constraint(equalTo: filterBar.centerYAnchor),

            summaryBar.topAnchor.constraint(equalTo: filterBar.bottomAnchor, constant: 6),
            summaryBar.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            summaryBar.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            summaryBar.heightAnchor.constraint(equalToConstant: 24),

            summary.leadingAnchor.constraint(equalTo: summaryBar.leadingAnchor, constant: 2),
            summary.centerYAnchor.constraint(equalTo: summaryBar.centerYAnchor),
            summary.trailingAnchor.constraint(lessThanOrEqualTo: statusSeg.leadingAnchor, constant: -8),

            statusSeg.trailingAnchor.constraint(equalTo: summaryBar.trailingAnchor),
            statusSeg.centerYAnchor.constraint(equalTo: summaryBar.centerYAnchor),

            scroll.topAnchor.constraint(equalTo: summaryBar.bottomAnchor, constant: 7),
            scroll.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: container.bottomAnchor),

            doc.topAnchor.constraint(equalTo: scroll.contentView.topAnchor),
            doc.leadingAnchor.constraint(equalTo: scroll.contentView.leadingAnchor),
            doc.trailingAnchor.constraint(equalTo: scroll.contentView.trailingAnchor),

            stack.topAnchor.constraint(equalTo: doc.topAnchor, constant: 2),
            stack.leadingAnchor.constraint(equalTo: doc.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -4),
            stack.bottomAnchor.constraint(equalTo: doc.bottomAnchor, constant: -8),
        ])

        return container
    }

    // MARK: - Tab 3: 权限与守护诊断（可滚动卡片容器 + R14 可折叠平铺宿主桥接管理）

    private func buildPermissionsTab() -> NSView {
        let container = NSView()

        let scroll = NSScrollView()
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = false
        scroll.autohidesScrollers = true
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        permScrollView = scroll

        let doc = FlippedView()
        doc.translatesAutoresizingMaskIntoConstraints = false
        scroll.documentView = doc
        permDocView = doc

        // 1. 辅助功能卡片
        let axCard = makeCard()
        let axTitle = makeLabel("", size: 14, weight: .semibold)
        axTitleLabel = axTitle
        let axSub = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.58))
        axSubLabel = axSub
        let axSt = makeLabel("", size: 12.5, weight: .bold)
        axSt.alignment = .right
        axSt.setContentCompressionResistancePriority(.required, for: .horizontal)
        axSt.setContentHuggingPriority(.required, for: .horizontal)
        axStatusLabel = axSt
        let axBtn = NSButton(title: "", target: self, action: #selector(openAccessibility))
        axBtn.translatesAutoresizingMaskIntoConstraints = false
        axBtn.bezelStyle = .rounded
        axBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        axBtn.setContentHuggingPriority(.required, for: .horizontal)
        axGrantButton = axBtn
        for sub in [axTitle, axSub, axSt, axBtn] { axCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            axCard.heightAnchor.constraint(equalToConstant: 62),
            axTitle.topAnchor.constraint(equalTo: axCard.topAnchor, constant: 10),
            axTitle.leadingAnchor.constraint(equalTo: axCard.leadingAnchor, constant: 16),
            axTitle.trailingAnchor.constraint(lessThanOrEqualTo: axSt.leadingAnchor, constant: -10),
            axSub.topAnchor.constraint(equalTo: axTitle.bottomAnchor, constant: 4),
            axSub.leadingAnchor.constraint(equalTo: axTitle.leadingAnchor),
            axSub.trailingAnchor.constraint(lessThanOrEqualTo: axSt.leadingAnchor, constant: -10),
            axBtn.trailingAnchor.constraint(equalTo: axCard.trailingAnchor, constant: -16),
            axBtn.centerYAnchor.constraint(equalTo: axCard.centerYAnchor),
            axBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 82),
            axSt.trailingAnchor.constraint(equalTo: axBtn.leadingAnchor, constant: -12),
            axSt.centerYAnchor.constraint(equalTo: axCard.centerYAnchor),
        ])

        // 2. 屏幕录制卡片
        let scCard = makeCard()
        let scTitle = makeLabel("", size: 14, weight: .semibold)
        scTitleLabel = scTitle
        let scSub = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.58))
        scSubLabel = scSub
        let scSt = makeLabel("", size: 12.5, weight: .bold)
        scSt.alignment = .right
        scSt.setContentCompressionResistancePriority(.required, for: .horizontal)
        scSt.setContentHuggingPriority(.required, for: .horizontal)
        scStatusLabel = scSt
        let scBtn = NSButton(title: "", target: self, action: #selector(openScreenRecording))
        scBtn.translatesAutoresizingMaskIntoConstraints = false
        scBtn.bezelStyle = .rounded
        scBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        scBtn.setContentHuggingPriority(.required, for: .horizontal)
        scGrantButton = scBtn
        for sub in [scTitle, scSub, scSt, scBtn] { scCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            scCard.heightAnchor.constraint(equalToConstant: 62),
            scTitle.topAnchor.constraint(equalTo: scCard.topAnchor, constant: 10),
            scTitle.leadingAnchor.constraint(equalTo: scCard.leadingAnchor, constant: 16),
            scTitle.trailingAnchor.constraint(lessThanOrEqualTo: scSt.leadingAnchor, constant: -10),
            scSub.topAnchor.constraint(equalTo: scTitle.bottomAnchor, constant: 4),
            scSub.leadingAnchor.constraint(equalTo: scTitle.leadingAnchor),
            scSub.trailingAnchor.constraint(lessThanOrEqualTo: scSt.leadingAnchor, constant: -10),
            scBtn.trailingAnchor.constraint(equalTo: scCard.trailingAnchor, constant: -16),
            scBtn.centerYAnchor.constraint(equalTo: scCard.centerYAnchor),
            scBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 82),
            scSt.trailingAnchor.constraint(equalTo: scBtn.leadingAnchor, constant: -12),
            scSt.centerYAnchor.constraint(equalTo: scCard.centerYAnchor),
        ])

        // 3. 宿主一键接入卡片（默认折叠；整行点击或 Space/Enter 展开 8 家宿主平铺网格；右侧批量按钮独立不触发折叠）
        let hostCard = makeCard()
        // 卡片底色固定为深色，避免浅色外观下原生按钮使用黑色文字。
        hostCard.appearance = NSAppearance(named: .darkAqua)
        hostBridgeCard = hostCard

        let headerRow = ClickableCardView()
        headerRow.translatesAutoresizingMaskIntoConstraints = false
        headerRow.identifier = NSUserInterfaceItemIdentifier("host-bridge-header")
        headerRow.layer?.cornerRadius = 11
        headerRow.normalBackground = NSColor.clear.cgColor
        headerRow.hoverBackground = NSColor.white.withAlphaComponent(0.045).cgColor
        headerRow.onClick = { [weak self] in
            self?.toggleHostBridgeExpanded()
        }
        hostBridgeHeaderRow = headerRow

        let chevron = makeLabel("▸", size: 15.5, weight: .bold, color: NSColor.white.withAlphaComponent(0.78))
        chevron.alignment = .center
        chevron.setContentCompressionResistancePriority(.required, for: .horizontal)
        chevron.setContentHuggingPriority(.required, for: .horizontal)
        chevron.identifier = NSUserInterfaceItemIdentifier("host-bridge-chevron")
        hostBridgeChevronLabel = chevron

        let hTitle = makeLabel("", size: 13.5, weight: .semibold)
        hTitle.usesSingleLineMode = false
        hTitle.maximumNumberOfLines = 2
        hTitle.lineBreakMode = .byWordWrapping
        hTitle.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        hTitle.setContentHuggingPriority(.defaultLow, for: .horizontal)
        hTitle.setContentHuggingPriority(.required, for: .vertical)
        hostIntTitleLabel = hTitle

        let hSub = makeLabel("", size: 11.4, weight: .medium, color: NSColor.white.withAlphaComponent(0.72))
        hSub.usesSingleLineMode = false
        hSub.maximumNumberOfLines = 2
        hSub.lineBreakMode = .byWordWrapping
        hSub.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        hSub.setContentHuggingPriority(.defaultLow, for: .horizontal)
        hSub.setContentHuggingPriority(.required, for: .vertical)
        hSub.identifier = NSUserInterfaceItemIdentifier("host-bridge-summary")
        hostIntSubLabel = hSub

        let hBtn = NSButton(title: "", target: self, action: #selector(handleIntegrateHosts))
        hBtn.translatesAutoresizingMaskIntoConstraints = false
        hBtn.bezelStyle = .rounded
        hBtn.bezelColor = modeControlBezel("app")
        hBtn.contentTintColor = .white
        hBtn.identifier = NSUserInterfaceItemIdentifier("host-bridge-connect-all")
        hBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        hBtn.setContentHuggingPriority(.required, for: .horizontal)
        hostIntButton = hBtn

        for sub in [chevron, hTitle, hSub, hBtn] { headerRow.addSubview(sub) }
        hostCard.addSubview(headerRow)

        let headerBottom = headerRow.bottomAnchor.constraint(equalTo: hostCard.bottomAnchor)
        hostBridgeHeaderBottomConstraint = headerBottom
        let headerSoftHeight = headerRow.heightAnchor.constraint(equalToConstant: 62)
        headerSoftHeight.priority = .defaultLow

        NSLayoutConstraint.activate([
            headerRow.topAnchor.constraint(equalTo: hostCard.topAnchor),
            headerRow.leadingAnchor.constraint(equalTo: hostCard.leadingAnchor),
            headerRow.trailingAnchor.constraint(equalTo: hostCard.trailingAnchor),
            headerRow.heightAnchor.constraint(greaterThanOrEqualToConstant: 62),
            headerSoftHeight,
            headerBottom,

            chevron.leadingAnchor.constraint(equalTo: headerRow.leadingAnchor, constant: 12),
            chevron.topAnchor.constraint(equalTo: headerRow.topAnchor, constant: 9),
            chevron.widthAnchor.constraint(equalToConstant: 16),

            hTitle.topAnchor.constraint(equalTo: headerRow.topAnchor, constant: 10),
            hTitle.leadingAnchor.constraint(equalTo: chevron.trailingAnchor, constant: 5),
            hTitle.trailingAnchor.constraint(lessThanOrEqualTo: hBtn.leadingAnchor, constant: -10),

            hSub.topAnchor.constraint(equalTo: hTitle.bottomAnchor, constant: 4),
            hSub.leadingAnchor.constraint(equalTo: hTitle.leadingAnchor),
            hSub.trailingAnchor.constraint(lessThanOrEqualTo: hBtn.leadingAnchor, constant: -10),
            hSub.bottomAnchor.constraint(lessThanOrEqualTo: headerRow.bottomAnchor, constant: -10),

            hBtn.trailingAnchor.constraint(equalTo: headerRow.trailingAnchor, constant: -14),
            hBtn.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),
        ])

        // 折叠抽屉容器（默认不挂载到 hostCard，展开时动态挂载，彻底避免隐藏视图 Auto Layout 冲突）
        let drawer = NSView()
        drawer.translatesAutoresizingMaskIntoConstraints = false
        drawer.identifier = NSUserInterfaceItemIdentifier("host-bridge-drawer")
        hostBridgeDrawer = drawer

        let drawerDivider = NSView()
        drawerDivider.translatesAutoresizingMaskIntoConstraints = false
        drawerDivider.wantsLayer = true
        drawerDivider.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.08).cgColor
        drawer.addSubview(drawerDivider)

        let gridContainer = NSView()
        gridContainer.translatesAutoresizingMaskIntoConstraints = false
        gridContainer.identifier = NSUserInterfaceItemIdentifier("host-bridge-grid")
        drawer.addSubview(gridContainer)
        hostBridgeGridContainer = gridContainer

        NSLayoutConstraint.activate([
            drawerDivider.topAnchor.constraint(equalTo: drawer.topAnchor),
            drawerDivider.leadingAnchor.constraint(equalTo: drawer.leadingAnchor, constant: 14),
            drawerDivider.trailingAnchor.constraint(equalTo: drawer.trailingAnchor, constant: -14),
            drawerDivider.heightAnchor.constraint(equalToConstant: 1),

            gridContainer.topAnchor.constraint(equalTo: drawerDivider.bottomAnchor, constant: 10),
            gridContainer.leadingAnchor.constraint(equalTo: drawer.leadingAnchor, constant: 12),
            gridContainer.trailingAnchor.constraint(equalTo: drawer.trailingAnchor, constant: -12),
            gridContainer.bottomAnchor.constraint(equalTo: drawer.bottomAnchor, constant: -12),
        ])

        // 4. 守护进程卡片
        let daemonCard = makeCard()
        let dTitle = makeLabel("", size: 13.5, weight: .semibold)
        daemonTitleLabel = dTitle
        let dDesc = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.62))
        daemonDescLabel = dDesc
        let dStat = makeLabel("", size: 11.5, weight: .medium, color: accentCyan)
        daemonStatusLabel = dStat
        for sub in [dTitle, dDesc, dStat] { daemonCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            daemonCard.heightAnchor.constraint(equalToConstant: 74),
            dTitle.topAnchor.constraint(equalTo: daemonCard.topAnchor, constant: 10),
            dTitle.leadingAnchor.constraint(equalTo: daemonCard.leadingAnchor, constant: 16),
            dTitle.trailingAnchor.constraint(equalTo: daemonCard.trailingAnchor, constant: -16),
            dDesc.topAnchor.constraint(equalTo: dTitle.bottomAnchor, constant: 4),
            dDesc.leadingAnchor.constraint(equalTo: dTitle.leadingAnchor),
            dDesc.trailingAnchor.constraint(equalTo: dTitle.trailingAnchor),
            dStat.topAnchor.constraint(equalTo: dDesc.bottomAnchor, constant: 5),
            dStat.leadingAnchor.constraint(equalTo: dTitle.leadingAnchor),
            dStat.trailingAnchor.constraint(equalTo: dTitle.trailingAnchor),
        ])

        // 5. 排障提示区（内容自动适应换行高度，避免与底部反馈文案重叠）
        let tipCard = makeCard()
        let tipTitle = makeLabel("", size: 12.5, weight: .semibold, color: accentAmber)
        tipTitleLabel = tipTitle
        let tipBody = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.78))
        tipBody.usesSingleLineMode = false
        tipBody.maximumNumberOfLines = 0
        tipBody.lineBreakMode = .byWordWrapping
        tipBody.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        tipBodyLabel = tipBody
        let feedback = makeLabel("", size: 11.5, weight: .medium, color: accentGreen)
        feedback.usesSingleLineMode = false
        feedback.maximumNumberOfLines = 3
        feedback.lineBreakMode = .byWordWrapping
        feedback.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        permHintLabel = feedback
        for sub in [tipTitle, tipBody, feedback] { tipCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            tipCard.heightAnchor.constraint(greaterThanOrEqualToConstant: 112),
            tipTitle.topAnchor.constraint(equalTo: tipCard.topAnchor, constant: 12),
            tipTitle.leadingAnchor.constraint(equalTo: tipCard.leadingAnchor, constant: 16),
            tipTitle.trailingAnchor.constraint(equalTo: tipCard.trailingAnchor, constant: -16),
            tipBody.topAnchor.constraint(equalTo: tipTitle.bottomAnchor, constant: 6),
            tipBody.leadingAnchor.constraint(equalTo: tipTitle.leadingAnchor),
            tipBody.trailingAnchor.constraint(equalTo: tipTitle.trailingAnchor),
            feedback.topAnchor.constraint(greaterThanOrEqualTo: tipBody.bottomAnchor, constant: 8),
            feedback.leadingAnchor.constraint(equalTo: tipTitle.leadingAnchor),
            feedback.trailingAnchor.constraint(equalTo: tipTitle.trailingAnchor),
            feedback.bottomAnchor.constraint(equalTo: tipCard.bottomAnchor, constant: -10),
        ])

        for sub in [axCard, scCard, hostCard, daemonCard, tipCard] { doc.addSubview(sub) }
        NSLayoutConstraint.activate([
            axCard.topAnchor.constraint(equalTo: doc.topAnchor, constant: 2),
            axCard.leadingAnchor.constraint(equalTo: doc.leadingAnchor),
            axCard.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -4),

            scCard.topAnchor.constraint(equalTo: axCard.bottomAnchor, constant: 9),
            scCard.leadingAnchor.constraint(equalTo: doc.leadingAnchor),
            scCard.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -4),

            hostCard.topAnchor.constraint(equalTo: scCard.bottomAnchor, constant: 9),
            hostCard.leadingAnchor.constraint(equalTo: doc.leadingAnchor),
            hostCard.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -4),

            daemonCard.topAnchor.constraint(equalTo: hostCard.bottomAnchor, constant: 9),
            daemonCard.leadingAnchor.constraint(equalTo: doc.leadingAnchor),
            daemonCard.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -4),

            tipCard.topAnchor.constraint(equalTo: daemonCard.bottomAnchor, constant: 9),
            tipCard.leadingAnchor.constraint(equalTo: doc.leadingAnchor),
            tipCard.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -4),
            tipCard.bottomAnchor.constraint(equalTo: doc.bottomAnchor, constant: -6),
        ])

        // 6. 底部固定操作条（小尺寸按钮确保 680/820/920 中英文全部单行零截断零重叠）
        let footer = NSView()
        footer.translatesAutoresizingMaskIntoConstraints = false
        let resetBtn = NSButton(title: "", target: self, action: #selector(handleResetStaleTCC))
        resetBtn.translatesAutoresizingMaskIntoConstraints = false
        resetBtn.bezelStyle = .rounded
        resetBtn.controlSize = .small
        resetBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        resetBtn.setContentHuggingPriority(.required, for: .horizontal)
        resetTCCButton = resetBtn

        let revealBtn = NSButton(title: "", target: self, action: #selector(handleRevealApp))
        revealBtn.translatesAutoresizingMaskIntoConstraints = false
        revealBtn.bezelStyle = .rounded
        revealBtn.controlSize = .small
        revealBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        revealBtn.setContentHuggingPriority(.required, for: .horizontal)
        revealAppButton = revealBtn

        let refreshBtn = NSButton(title: "", target: self, action: #selector(handleManualRefresh))
        refreshBtn.translatesAutoresizingMaskIntoConstraints = false
        refreshBtn.bezelStyle = .rounded
        refreshBtn.controlSize = .small
        refreshBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        refreshBtn.setContentHuggingPriority(.required, for: .horizontal)
        permRefreshButton = refreshBtn

        let relaunchBtn = NSButton(title: "", target: self, action: #selector(handleRelaunch))
        relaunchBtn.translatesAutoresizingMaskIntoConstraints = false
        relaunchBtn.bezelStyle = .rounded
        relaunchBtn.controlSize = .small
        relaunchBtn.keyEquivalent = "\r"
        relaunchBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
        relaunchBtn.setContentHuggingPriority(.required, for: .horizontal)
        relaunchButton = relaunchBtn

        for sub in [resetBtn, revealBtn, refreshBtn, relaunchBtn] { footer.addSubview(sub) }
        NSLayoutConstraint.activate([
            footer.heightAnchor.constraint(equalToConstant: 30),
            resetBtn.leadingAnchor.constraint(equalTo: footer.leadingAnchor),
            resetBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
            revealBtn.leadingAnchor.constraint(equalTo: resetBtn.trailingAnchor, constant: 8),
            revealBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
            revealBtn.trailingAnchor.constraint(lessThanOrEqualTo: refreshBtn.leadingAnchor, constant: -8),
            relaunchBtn.trailingAnchor.constraint(equalTo: footer.trailingAnchor),
            relaunchBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
            refreshBtn.trailingAnchor.constraint(equalTo: relaunchBtn.leadingAnchor, constant: -8),
            refreshBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
        ])

        container.addSubview(scroll)
        container.addSubview(footer)
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: container.topAnchor),
            scroll.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: footer.topAnchor, constant: -10),

            doc.topAnchor.constraint(equalTo: scroll.contentView.topAnchor),
            doc.leadingAnchor.constraint(equalTo: scroll.contentView.leadingAnchor),
            doc.trailingAnchor.constraint(equalTo: scroll.contentView.trailingAnchor),

            footer.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            footer.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            footer.bottomAnchor.constraint(equalTo: container.bottomAnchor),
        ])

        return container
    }

    // MARK: - 中英文双语文案刷新（含侧边栏语言下拉框）

    func applyLocalization() {
        let setting = SynapseConfigStore.currentLanguageSetting()
        let lang = L10n.overrideLang ?? AppLang.resolve(setting: setting)
        lastAppliedLang = lang
        lastAppliedLangSetting = setting
        synapseCanvas?.lang = lang

        sidebarSubtitleLabel?.stringValue = L10n.t("全可见 Agent 神经总线", "Visible Agent Neural Bus", lang: lang)
        sidebarSectionLabel?.stringValue = L10n.t("控制台导航", "WORKSPACE", lang: lang)
        navButtons[.routing]?.setTitle(L10n.t("神经突触与路由", "Synapse & Routing", lang: lang))
        navButtons[.tasks]?.setTitle(L10n.t("任务监控台", "Task Monitor", lang: lang))
        navButtons[.permissions]?.setTitle(L10n.t("权限与守护", "Permissions", lang: lang))

        if let pop = languagePopup {
            pop.removeAllItems()
            pop.addItems(withTitles: [
                L10n.t("跟随系统", "System", lang: lang),
                "简体中文",
                "English",
            ])
            switch setting {
            case "zh": pop.selectItem(at: 1)
            case "en": pop.selectItem(at: 2)
            default: pop.selectItem(at: 0)
            }
        }

        pinButton?.title = isPinnedOnTop ? L10n.t("已置顶", "Pinned", lang: lang) : L10n.t("置顶窗口", "Pin on Top", lang: lang)

        updatePageTitle(lang: lang)

        // Tab 1（单节点配置卡 + 底部策略条）
        inspectorModeCaption?.stringValue = L10n.t("本机使用与回传方式", "Local Channel on This Mac", lang: lang)
        inspectorACPField?.placeholderString = L10n.t("例如：opencode acp 或 acpx codex", "e.g. opencode acp or acpx codex", lang: lang)
        let displayCfg = LocalEnvironmentDetector.shortenHomePath(SynapseConfigStore.configURL.path)
        configSavedHint?.stringValue = displayCfg

        presetCaptionLabel?.stringValue = L10n.t("一键全部切换", "Quick Preset", lang: lang)
        presetControl?.setLabel(L10n.t("智能默认", "Smart Auto", lang: lang), forSegment: 0)
        presetControl?.setLabel(L10n.t("全部原窗口 App", "All Visible App", lang: lang), forSegment: 1)
        presetControl?.setLabel(L10n.t("全部仅提醒", "All Alert Me", lang: lang), forSegment: 2)

        minIdleTitleLabel?.stringValue = L10n.t("防打扰空闲阈值：", "Idle Guard:", lang: lang)
        copyMCPButton?.title = L10n.t("复制 MCP 配置", "Copy MCP JSON", lang: lang)
        openCfgButton?.title = L10n.t("打开 config.json", "Reveal config.json", lang: lang)
        revertConfigButton?.title = L10n.t("还原", "Revert", lang: lang)
        saveConfigButton?.title = L10n.t("保存配置", "Save Config", lang: lang)

        // Tab 2（仅保留 3 项：按目标会话 / 按源会话 / 按对话；旧配置 status/flat 读时无副作用归一化为 target）
        taskGroupCaption?.stringValue = L10n.t("分组", "Group", lang: lang)
        if let pop = taskGroupPopup {
            pop.removeAllItems()
            pop.addItems(withTitles: [
                L10n.t("按目标会话", "By Target Session", lang: lang),
                L10n.t("按源会话", "By Source Session", lang: lang),
                L10n.t("按对话", "By Conversation", lang: lang),
            ])
            switch effectiveTaskGroupMode() {
            case "caller": pop.selectItem(at: 1)
            case "conversation": pop.selectItem(at: 2)
            default: pop.selectItem(at: 0)
            }
        }
        updateTaskScopeButtons(lang: lang)
        openDirButton?.title = L10n.t("目录", "Folder", lang: lang)
        taskRefreshButton?.title = L10n.t("刷新", "Refresh", lang: lang)

        // Tab 3
        axTitleLabel?.stringValue = L10n.t("1. 辅助功能（Accessibility）", "1. Accessibility Permission", lang: lang)
        axSubLabel?.stringValue = L10n.t("用于读取窗口 UI 树、检测未发送草稿、安全粘贴与发送", "Reads UI tree, protects unsent drafts, and pastes/sends safely", lang: lang)
        axGrantButton?.title = L10n.t("去授权", "Authorize", lang: lang)

        scTitleLabel?.stringValue = L10n.t("2. 屏幕录制（Screen Recording）", "2. Screen Recording Permission", lang: lang)
        scSubLabel?.stringValue = L10n.t("用于识别窗口标题与按窗口 ID 无声截屏核验（勾选后需重启生效）", "Reads window titles & silent window capture (relaunch required)", lang: lang)
        scGrantButton?.title = L10n.t("去授权", "Authorize", lang: lang)

        hostIntTitleLabel?.stringValue = L10n.t("3. 宿主一键桥接（仅 MCP）", "3. Host Bridge (MCP Only)", lang: lang)
        hostIntButton?.title = L10n.t("一键桥接全部", "Bridge All", lang: lang)
        hostBridgeHeaderRow?.toolTip = L10n.t(
            "点击整行或按 Space/Enter 展开/收起本机已安装宿主的 MCP 桥接管理",
            "Click row or press Space/Enter to expand/collapse installed host MCP bridges",
            lang: lang
        )

        daemonTitleLabel?.stringValue = L10n.t("4. 全机共享守护进程（Unix Domain Socket）", "4. Shared Local Daemon (Unix Domain Socket)", lang: lang)
        daemonDescLabel?.stringValue = L10n.t("所有 Agent 的 CLI 请求均转发给本 App 执行，全机只需授权一次。", "All Agent CLI commands forward to this App so you only authorize once.", lang: lang)

        tipTitleLabel?.stringValue = L10n.t("如果明明勾了仍显示「未授权」（macOS 本地签名常见情况）", "Still showing Missing after toggling? (macOS ad-hoc signing tip)", lang: lang)
        tipBodyLabel?.stringValue = L10n.t(
            "① 点下方「清理旧授权记录」（清掉升级重编前留下的旧哈希记录，单纯关再开开关无效）。\n② 依次点上方两个「去授权」重新勾选 AgentSynapse（找不到时点「在 Finder 显示 App」直接拖进列表；屏幕录制弹窗问重启时先点「以后」）。\n③ 全部勾完后点右下角「重启生效」，窗口会自动弹回前台并全绿。授权期间可点右上角「置顶窗口」或用 Cmd+Tab 切回。",
            "1. Click 'Reset Stale TCC' below to clear old signature hashes (toggling switches off/on does not clear them).\n2. Click both 'Authorize' buttons to re-enable AgentSynapse (use 'Reveal App' to drag it into Settings; click 'Later' if macOS prompts to quit mid-setup).\n3. Click 'Relaunch' once both are enabled. Use 'Pin on Top' or Cmd+Tab anytime to return to this window.",
            lang: lang
        )

        resetTCCButton?.title = L10n.t("清理旧授权记录", "Reset Stale TCC", lang: lang)
        revealAppButton?.title = L10n.t("在 Finder 显示 App", "Reveal App", lang: lang)
        permRefreshButton?.title = L10n.t("刷新状态", "Refresh", lang: lang)
        relaunchButton?.title = L10n.t("重启生效", "Relaunch", lang: lang)

        applyHostBridgeSummaryAndGrid(lang: lang, preserveScroll: true)
    }

    private func updatePageTitle(lang: AppLang? = nil) {
        switch currentTab {
        case .routing:
            pageTitleLabel?.stringValue = L10n.t("神经突触与路由", "Synapse & Routing", lang: lang)
        case .tasks:
            pageTitleLabel?.stringValue = L10n.t("任务监控台", "Task Monitor", lang: lang)
        case .permissions:
            pageTitleLabel?.stringValue = L10n.t("权限与守护诊断", "Permissions & Daemon", lang: lang)
        }
    }

    // MARK: - 刷新全部状态（双阶段：轻量首屏秒级绘制 + 后台单队列异步增量富化 + 过期代次丢弃）

    func refreshAll(forceTasksRedraw: Bool = false, forceMetaRefresh: Bool = false) {
        let curSetting = SynapseConfigStore.currentLanguageSetting()
        let curLang = L10n.overrideLang ?? AppLang.resolve(setting: curSetting)
        let langChanged = (lastAppliedLang != curLang || lastAppliedLangSetting != curSetting)
        if langChanged {
            lastTransientHint = nil
            if let fb = hostBridgeFeedback {
                permHintLabel?.stringValue = L10n.t(fb.zh, fb.en, lang: curLang)
                permHintLabel?.textColor = fb.isWarning ? accentAmber : accentGreen
            } else {
                permHintLabel?.stringValue = ""
            }
            applyLocalization()
            onLanguageChanged?()
        }
        let perms = Permissions.check(prompt: false)
        refreshRoutingTab()
        refreshPermissionsTab(perms: perms)

        refreshGeneration &+= 1
        let gen = refreshGeneration

        // Phase 1：冷打开、首次切页、显式操作或语言切换时，立刻用本地 task.json + 可信内存缓存完成首屏绘制（无上限全量读取，零截断漏项）
        if recentTasksCache.isEmpty || forceTasksRedraw || langChanged {
            let fastTasks = DispatchTaskSummary.loadRecentFast(limit: Int.max)
            applyTasksRefresh(tasks: fastTasks, permsReady: perms.ready, force: langChanged)
        }

        let needConversations = (effectiveTaskGroupMode() == "conversation") || !recentConversationsCache.isEmpty
        isRefreshingTasks = true
        refreshQueue.async { [weak self] in
            if forceMetaRefresh {
                DispatchTaskSummary.invalidateSessionMetaCache()
            }
            let enrichedTasks = DispatchTaskSummary.loadRecent(limit: Int.max)
            let convs = needConversations ? ConversationRecord.loadAll(limit: Int.max) : []
            var resolvedParticipantTitles: [String: String] = [:]
            if !convs.isEmpty {
                var seenKeys: Set<String> = []
                for c in convs {
                    for p in c.participants {
                        let k = "\(p.agent):\(p.session)"
                        if seenKeys.insert(k).inserted {
                            resolvedParticipantTitles[k] = DispatchTaskSummary.resolveParticipantDisplayTitle(agent: p.agent, sessionId: p.session)
                        }
                    }
                    for m in c.messages {
                        let fk = "\(m.fromAgent):\(m.fromSession)"
                        if seenKeys.insert(fk).inserted {
                            resolvedParticipantTitles[fk] = DispatchTaskSummary.resolveParticipantDisplayTitle(agent: m.fromAgent, sessionId: m.fromSession)
                        }
                        let tk = "\(m.toAgent):\(m.toSession)"
                        if seenKeys.insert(tk).inserted {
                            resolvedParticipantTitles[tk] = DispatchTaskSummary.resolveParticipantDisplayTitle(agent: m.toAgent, sessionId: m.toSession)
                        }
                    }
                }
            }
            DispatchQueue.main.async {
                guard let self else { return }
                self.applyAsyncEnrichmentResult(
                    generation: gen,
                    tasks: enrichedTasks,
                    conversations: convs,
                    participantTitles: resolvedParticipantTitles,
                    permsReady: perms.ready
                )
            }
        }
    }

    /// 异步富化回调落点：严格校验 generation，丢弃并发过期回调；无变化时指纹命中跳过重绘，保持滚动与展开状态
    private func applyAsyncEnrichmentResult(
        generation: UInt64,
        tasks: [DispatchTaskSummary],
        conversations: [ConversationRecord],
        participantTitles: [String: String],
        permsReady: Bool
    ) {
        guard generation == refreshGeneration else { return }
        isRefreshingTasks = false
        if !conversations.isEmpty || SynapseConfigStore.taskGroupBy() == "conversation" {
            recentConversationsCache = conversations
            if !participantTitles.isEmpty {
                for (k, v) in participantTitles {
                    conversationParticipantTitlesCache[k] = v
                }
            }
        }
        applyTasksRefresh(tasks: tasks, permsReady: permsReady, force: false)
    }

    private func applyTasksRefresh(tasks: [DispatchTaskSummary], permsReady: Bool, force: Bool) {
        let activeTasks = tasks.filter { !$0.isSynapseArchived && $0.isActive }

        if permsReady {
            statusPill?.stringValue = activeTasks.isEmpty
                ? L10n.t("● 权限已就绪 · 守护在线", "● Ready · Daemon Online")
                : L10n.t("● 权限已就绪 · \(activeTasks.count) 项运行中", "● Ready · \(activeTasks.count) Active")
            statusPill?.textColor = accentGreen
        } else {
            statusPill?.stringValue = L10n.t("● 尚缺系统权限", "● Permissions Needed")
            statusPill?.textColor = accentAmber
        }

        // 永久不向侧栏「任务监控台」写入活跃数字角标；权限警示标继续保留
        navButtons[.permissions]?.setNeedsAttention(!permsReady)

        synapseCanvas?.permissionsReady = permsReady
        synapseCanvas?.activeTasks = activeTasks
        synapseCanvas?.selectedAgentId = selectedAgentId
        synapseCanvas?.lang = L10n.current
        synapseCanvas?.needsDisplay = true

        refreshTasksTab(tasks: tasks, force: force)
    }

    private func selectAgent(_ agentId: String, fireBurst: Bool) {
        selectedAgentId = agentId
        synapseCanvas?.selectedAgentId = agentId
        if fireBurst {
            synapseCanvas?.triggerBurst(agentId: agentId)
        }
        refreshRoutingTab()
    }

    // MARK: - 路由配置草稿管理（切换仅改内存草稿，点击「保存配置」才写盘）

    private func reloadDraftFromDisk() {
        draftModes.removeAll()
        draftApps.removeAll()
        draftTerminals.removeAll()
        draftACPCommands.removeAll()
        for meta in SynapseConfigStore.installedAgents {
            draftModes[meta.id] = SynapseConfigStore.currentMode(for: meta.id)
            draftApps[meta.id] = SynapseConfigStore.currentApp(for: meta.id)
            if meta.supportsTUI {
                draftTerminals[meta.id] = SynapseConfigStore.currentTerminal(for: meta.id)
            }
            draftACPCommands[meta.id] = SynapseConfigStore.currentACPCommand(for: meta.id)
        }
        draftDisabledAgents = SynapseConfigStore.disabledAgents()
        draftMinIdle = SynapseConfigStore.minIdleSeconds()
        draftIdleTimeout = SynapseConfigStore.idleTimeoutSeconds()
        hasLoadedDraft = true
        isDraftDirty = false
    }

    private func ensureDraftLoaded() {
        if !hasLoadedDraft {
            reloadDraftFromDisk()
        }
    }

    private func draftMode(for agentId: String) -> String {
        ensureDraftLoaded()
        let avail = SynapseConfigStore.availableModes(for: agentId)
        if let v = draftModes[agentId], avail.contains(v) {
            return v
        }
        return SynapseConfigStore.currentMode(for: agentId)
    }

    private func draftApp(for agentId: String) -> String {
        ensureDraftLoaded()
        let installed = SynapseConfigStore.installedApps(for: agentId)
        if let v = draftApps[agentId], installed.contains(v) {
            return v
        }
        return SynapseConfigStore.currentApp(for: agentId)
    }

    private func draftTerminal(for agentId: String) -> String {
        ensureDraftLoaded()
        let installed = SynapseConfigStore.installedTerminals()
        if let v = draftTerminals[agentId], installed.contains(v) {
            return v
        }
        return SynapseConfigStore.currentTerminal(for: agentId)
    }

    private func draftACP(for agentId: String) -> String {
        ensureDraftLoaded()
        return draftACPCommands[agentId] ?? SynapseConfigStore.currentACPCommand(for: agentId)
    }

    private func currentDraftPreset() -> String {
        let activeAgents = SynapseConfigStore.installedAgents
        guard !activeAgents.isEmpty else { return "auto" }
        let allApp = activeAgents.allSatisfy { a in
            let avail = SynapseConfigStore.availableModes(for: a.id)
            let expected = avail.contains("app") ? "app" : (avail.first ?? "notify")
            return draftMode(for: a.id) == expected
        }
        if allApp { return "app" }
        let allNotify = activeAgents.allSatisfy { draftMode(for: $0.id) == "notify" }
        if allNotify { return "notify" }
        let allDefault = activeAgents.allSatisfy { a in
            let avail = SynapseConfigStore.availableModes(for: a.id)
            let expected = avail.contains(a.defaultMode) ? a.defaultMode : (avail.first ?? "notify")
            return draftMode(for: a.id) == expected
        }
        if allDefault { return "auto" }
        return "custom"
    }

    private func recomputeDraftDirty() {
        ensureDraftLoaded()
        var dirty = false
        for meta in SynapseConfigStore.installedAgents {
            if draftMode(for: meta.id) != SynapseConfigStore.currentMode(for: meta.id) {
                dirty = true; break
            }
            if draftApp(for: meta.id) != SynapseConfigStore.currentApp(for: meta.id) {
                dirty = true; break
            }
            if meta.supportsTUI && draftTerminal(for: meta.id) != SynapseConfigStore.currentTerminal(for: meta.id) {
                dirty = true; break
            }
            let curAcp = draftACP(for: meta.id).trimmingCharacters(in: .whitespacesAndNewlines)
            let savedAcp = SynapseConfigStore.currentACPCommand(for: meta.id).trimmingCharacters(in: .whitespacesAndNewlines)
            if curAcp != savedAcp {
                dirty = true; break
            }
        }
        if draftDisabledAgents != SynapseConfigStore.disabledAgents() {
            dirty = true
        }
        if abs(draftMinIdle - SynapseConfigStore.minIdleSeconds()) > 0.01 {
            dirty = true
        }
        isDraftDirty = dirty
    }

    private func refreshRoutingTab() {
        // 未处于编辑态时，定时与磁盘配置保持同步（兼容 CLI 外部修改）；一旦有未保存修改绝不覆盖草稿
        if !hasLoadedDraft || !isDraftDirty {
            reloadDraftFromDisk()
        }

        let preset = currentDraftPreset()
        switch preset {
        case "auto":
            presetControl?.selectedSegment = 0
            presetControl?.selectedSegmentBezelColor = modeControlBezel("auto")
        case "app":
            presetControl?.selectedSegment = 1
            presetControl?.selectedSegmentBezelColor = modeControlBezel("app")
        case "notify":
            presetControl?.selectedSegment = 2
            presetControl?.selectedSegmentBezelColor = modeControlBezel("notify")
        default:
            presetControl?.selectedSegment = -1
        }

        let installed = SynapseConfigStore.installedAgents
        let enabledInstalled = installed.filter { !draftDisabledAgents.contains($0.id) }
        let disabledInstalled = installed.filter { draftDisabledAgents.contains($0.id) }

        // 更新已禁用 Agent 恢复胶囊条
        if let strip = disabledStripContainer, let stack = disabledStripStack {
            for v in stack.arrangedSubviews {
                stack.removeArrangedSubview(v)
                v.removeFromSuperview()
            }
            if disabledInstalled.isEmpty {
                strip.isHidden = true
                disabledStripHeightConstraint?.constant = 0
                disabledStripTopConstraint?.constant = 0
            } else {
                strip.isHidden = false
                disabledStripHeightConstraint?.constant = 28
                disabledStripTopConstraint?.constant = 8
                let cap = makeLabel(
                    L10n.t("已禁用（\(disabledInstalled.count)）:", "Disabled (\(disabledInstalled.count)):"),
                    size: 11,
                    weight: .medium,
                    color: NSColor.white.withAlphaComponent(0.55)
                )
                stack.addArrangedSubview(cap)
                for (i, dMeta) in disabledInstalled.enumerated() {
                    let btn = NSButton(title: "＋ \(dMeta.title)", target: self, action: #selector(handleReenableAgent(_:)))
                    btn.translatesAutoresizingMaskIntoConstraints = false
                    btn.bezelStyle = .rounded
                    btn.controlSize = .small
                    btn.tag = i
                    btn.identifier = NSUserInterfaceItemIdentifier(dMeta.id)
                    btn.toolTip = L10n.t("点击重新启用 \(dMeta.title)", "Click to re-enable \(dMeta.title)")
                    stack.addArrangedSubview(btn)

                    let rmBtn = NSButton(
                        title: L10n.t("移除 \(dMeta.title) MCP", "Remove \(dMeta.title) MCP"),
                        target: self,
                        action: #selector(handleRemoveDisabledAgentMCP(_:))
                    )
                    rmBtn.translatesAutoresizingMaskIntoConstraints = false
                    rmBtn.bezelStyle = .rounded
                    rmBtn.controlSize = .small
                    rmBtn.identifier = NSUserInterfaceItemIdentifier(dMeta.id)
                    rmBtn.toolTip = L10n.t(
                        "检查并移除 \(dMeta.title) 中的 Agent Synapse 配置，路由保持禁用",
                        "Review and remove Agent Synapse from \(dMeta.title) without enabling routing"
                    )
                    stack.addArrangedSubview(rmBtn)
                }
            }
        }

        disableAgentButton?.title = L10n.t("禁用路由", "Disable Route")
        disableAgentButton?.isEnabled = enabledInstalled.count > 1
        disableAgentButton?.toolTip = enabledInstalled.count > 1
            ? L10n.t("禁用该 Agent（点击保存时可选择仅禁用路由或同时移除托管 MCP）", "Disable this Agent (choose routing-only or also remove managed MCP on Save)")
            : L10n.t("至少保留 1 个启用中的 Agent", "Keep at least 1 enabled Agent")

        removeMCPButton?.title = L10n.t("移除 MCP", "Remove MCP")
        removeMCPButton?.isEnabled = !enabledInstalled.isEmpty
        removeMCPButton?.toolTip = L10n.t(
            "仅移除该宿主中由 Synapse 安装且未修改的 agent-synapse MCP（保留 Skill、其他配置与当前路由）",
            "Safely remove only unmodified Synapse-managed MCP from this host (keeps Skill, user settings & routing)"
        )

        let activeList = enabledInstalled.isEmpty ? installed : enabledInstalled
        sidecarButton?.isHidden = true
        if let meta = activeList.first(where: { $0.id == selectedAgentId }) ?? activeList.first {
            if selectedAgentId != meta.id {
                selectedAgentId = meta.id
                synapseCanvas?.selectedAgentId = meta.id
            }
            let availModes = SynapseConfigStore.availableModes(for: meta.id)
            let mode = draftMode(for: meta.id)
            let accent = modeAccent(mode)

            let installedApps = SynapseConfigStore.installedApps(for: meta.id)
            let installedTerms = SynapseConfigStore.installedTerminals()
            let cliPath = SynapseConfigStore.installedCLIPath(for: meta.id)
            let appName = draftApp(for: meta.id)
            let termName = draftTerminal(for: meta.id)

            inspectorCard?.layer?.borderColor = accent.withAlphaComponent(0.55).cgColor
            inspectorBadge?.appIcon = AgentIconResolver.icon(for: meta.id, appName: appName)
            inspectorBadge?.glyph = meta.glyph
            inspectorBadge?.accent = accent

            inspectorTitleLabel?.stringValue = meta.title
            var detectedParts: [String] = []
            if !installedApps.isEmpty {
                detectedParts.append(installedApps.joined(separator: " / "))
            }
            if let bin = meta.cliBinary, cliPath != nil {
                detectedParts.append("\(bin) CLI")
            }
            if meta.supportsTUI && cliPath != nil && !installedTerms.isEmpty {
                detectedParts.append(L10n.t("终端(\(installedTerms.joined(separator: "/")))", "TUI(\(installedTerms.joined(separator: "/")))"))
            }
            let detectedText = detectedParts.isEmpty
                ? L10n.t("未检测到本机组件", "No local runtime detected")
                : L10n.t("本机已装：\(detectedParts.joined(separator: " · "))", "Installed: \(detectedParts.joined(separator: " · "))")
            inspectorSubLabel?.stringValue = "\(meta.subtitle) · \(detectedText)"

            // 动态构建分段按钮：只展示本机实际已安装的通道（没装 CLI 不显示 CLI，没装 ACP 不显示 ACP）
            if let seg = inspectorModeControl {
                if currentInspectorModes != availModes || seg.segmentCount != availModes.count {
                    currentInspectorModes = availModes
                    seg.segmentCount = availModes.count
                }
                for (idx, m) in availModes.enumerated() {
                    seg.setLabel(L10n.modeLabel(m), forSegment: idx)
                    seg.setEnabled(true, forSegment: idx)
                }
                let selIdx = availModes.firstIndex(of: mode) ?? 0
                if seg.selectedSegment != selIdx {
                    seg.selectedSegment = selIdx
                }
                seg.selectedSegmentBezelColor = modeControlBezel(mode)
            }

            inspectorAppRow?.alphaValue = 1.0
            if mode == "app" {
                inspectorAppCaption?.stringValue = L10n.t("绑定的桌面窗口 App", "Target Desktop App")
                if meta.id == "agy" && appName == "Antigravity" && installedApps.contains(appName) {
                    inspectorAppCaption?.stringValue = L10n.t("目标 App", "Target App")
                    sidecarButton?.isHidden = false
                    updateDeliveryButton()
                    sidecarButton?.toolTip = isDraftDirty
                        ? L10n.t("先保存或还原路由修改", "Save or revert route changes first")
                        : L10n.t("管理 Antigravity 后台投递授权与连接状态", "Manage Antigravity background delivery and check the connection")
                }
                inspectorAppPopup?.isHidden = false
                inspectorACPField?.isHidden = true
                inspectorInfoLabel?.isHidden = true
                if let pop = inspectorAppPopup {
                    pop.isEnabled = !installedApps.isEmpty
                    let popKey = "app|\(meta.id)|\(L10n.current.rawValue)|\(installedApps.joined(separator: ","))"
                    if inspectorAppPopupKey != popKey || pop.numberOfItems == 0 {
                        inspectorAppPopupKey = popKey
                        pop.removeAllItems()
                        for rawApp in installedApps {
                            let label = LocalEnvironmentDetector.displayLabel(
                                forApp: rawApp,
                                totalInstalledCount: installedApps.count
                            )
                            pop.addItem(withTitle: label)
                            pop.lastItem?.representedObject = rawApp
                        }
                    }
                    if let targetIdx = installedApps.firstIndex(of: appName), pop.indexOfSelectedItem != targetIdx {
                        pop.selectItem(at: targetIdx)
                    }
                }
            } else if mode == "tui" {
                inspectorAppCaption?.stringValue = L10n.t("绑定的终端窗口（TUI）", "Target Terminal (TUI)")
                inspectorAppPopup?.isHidden = false
                inspectorACPField?.isHidden = true
                inspectorInfoLabel?.isHidden = true
                if let pop = inspectorAppPopup {
                    pop.isEnabled = !installedTerms.isEmpty
                    let popKey = "tui|\(meta.id)|\(L10n.current.rawValue)|\(installedTerms.joined(separator: ","))"
                    if inspectorAppPopupKey != popKey || pop.numberOfItems == 0 {
                        inspectorAppPopupKey = popKey
                        pop.removeAllItems()
                        for rawTerm in installedTerms {
                            let label = LocalEnvironmentDetector.displayLabel(
                                forApp: rawTerm,
                                totalInstalledCount: installedTerms.count
                            )
                            pop.addItem(withTitle: label)
                            pop.lastItem?.representedObject = rawTerm
                        }
                    }
                    if let targetIdx = installedTerms.firstIndex(of: termName), pop.indexOfSelectedItem != targetIdx {
                        pop.selectItem(at: targetIdx)
                    }
                }
            } else if mode == "cli" {
                inspectorAppCaption?.stringValue = L10n.t("本机 CLI 可执行文件", "Local CLI Executable")
                inspectorAppPopup?.isHidden = true
                inspectorACPField?.isHidden = true
                inspectorInfoLabel?.isHidden = false
                if let path = cliPath {
                    inspectorInfoLabel?.stringValue = LocalEnvironmentDetector.shortenHomePath(path)
                } else {
                    inspectorInfoLabel?.stringValue = L10n.t("未找到可执行文件", "Executable not found")
                }
            } else if mode == "acp" {
                inspectorAppCaption?.stringValue = L10n.t("ACP Server 命令（免 App）", "ACP Server Command (Zero-Perm)")
                inspectorAppPopup?.isHidden = true
                inspectorACPField?.isHidden = false
                inspectorInfoLabel?.isHidden = true
                if let field = inspectorACPField, field.currentEditor() == nil {
                    field.stringValue = draftACP(for: meta.id)
                }
            } else {
                inspectorAppCaption?.stringValue = L10n.t("当前回传行为", "Current Wake Behavior")
                inspectorAppPopup?.isHidden = true
                inspectorACPField?.isHidden = true
                inspectorInfoLabel?.isHidden = false
                inspectorInfoLabel?.stringValue = L10n.t(
                    "仅弹 macOS 系统横幅提醒你，不自动唤醒 Agent，也不切窗口",
                    "macOS alert for you only (does not auto-wake the Agent or switch windows)"
                )
            }
        }

        minIdleStepper?.doubleValue = draftMinIdle
        minIdleValueLabel?.stringValue = String(format: "%.1fs", draftMinIdle)

        let snap = IdleDetector.currentSnapshot()
        liveIdleLabel?.stringValue = L10n.t(
            String(format: "当前空闲：%.1fs", snap.overall),
            String(format: "Live Idle: %.1fs", snap.overall)
        )

        // 更新保存/还原按钮与未保存状态提示（统一翡翠绿品牌主色，不重复弹两份绿色提示）
        revertConfigButton?.isEnabled = isDraftDirty
        saveConfigButton?.isEnabled = isDraftDirty
        saveConfigButton?.bezelColor = isDraftDirty ? modeControlBezel("app") : nil

        let displayCfgPath = LocalEnvironmentDetector.shortenHomePath(SynapseConfigStore.configURL.path)
        if isDraftDirty {
            configSavedHint?.stringValue = L10n.t("● 有未保存修改", "● Unsaved Changes")
            configSavedHint?.textColor = accentAmber
            saveBarHintLabel?.stringValue = L10n.t(
                "● 预览中：点击右侧「保存配置」（⌘S）写入 \(displayCfgPath)",
                "● Previewing draft: click 'Save Config' (⌘S) to write \(displayCfgPath)"
            )
            saveBarHintLabel?.textColor = accentAmber
        } else if let transient = lastTransientHint {
            configSavedHint?.stringValue = displayCfgPath
            configSavedHint?.textColor = NSColor.white.withAlphaComponent(0.42)
            saveBarHintLabel?.stringValue = transient
            saveBarHintLabel?.textColor = lastTransientIsWarning ? accentAmber : accentGreen
        } else {
            configSavedHint?.stringValue = displayCfgPath
            configSavedHint?.textColor = NSColor.white.withAlphaComponent(0.42)
            saveBarHintLabel?.stringValue = L10n.t("当前配置已与磁盘同步", "All changes saved")
            saveBarHintLabel?.textColor = NSColor.white.withAlphaComponent(0.50)
        }

        synapseCanvas?.needsDisplay = true
    }

    private var readTint: NSColor { NSColor.white.withAlphaComponent(0.60) }

    private func taskDotColor(_ t: DispatchTaskSummary) -> NSColor {
        if t.isActive { return accentCyan }
        if let alert = TaskMonitorGrouping.alert(for: t) { return monitorRead.isRead(alert) ? readTint : accentAmber }
        if t.status == "woken" || t.status == "queued" || t.status == "notified" || t.status == "done" { return accentGreen }
        return accentRed
    }

    private func isConversationMessageActive(_ msg: ConversationMessageRecord, linkedTask: DispatchTaskSummary?) -> Bool {
        if let t = linkedTask { return t.isActive }
        return TaskMonitorGrouping.isStandaloneMessageActive(msg)
    }

    private func messageDotColor(_ msg: ConversationMessageRecord, linkedTask: DispatchTaskSummary?) -> NSColor {
        if let t = linkedTask { return taskDotColor(t) }
        if isConversationMessageActive(msg, linkedTask: nil) { return accentCyan }
        if let alert = TaskMonitorGrouping.alert(for: msg, linked: nil) {
            return monitorRead.isRead(alert) ? readTint : accentAmber
        }
        if msg.receiptVerified || msg.deliveryState == "returned_inline" || msg.status == "done" || msg.status == "woken" {
            return accentGreen
        }
        return accentRed
    }

    /// 规范化任务行主文案：以具体工作摘要为主（保留完整单行安全摘要如 `TEST_TASK_25. demo`，避免句点过早截断），缺失时回落安全方向与编号
    private func primaryTaskSummaryText(for t: DispatchTaskSummary) -> String {
        let candidates: [String?] = [t.workSummaryFull, t.workSummary, t.promptPreview]
        for raw in candidates {
            if let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty {
                let single = s
                    .replacingOccurrences(of: "\r\n", with: " ")
                    .replacingOccurrences(of: "\n", with: " ")
                    .replacingOccurrences(of: "\r", with: " ")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if !single.isEmpty { return single }
            }
        }
        return L10n.t(
            "\(t.callerAgent) → \(t.targetAgent) · \(t.statusLabel) (#\(t.task.prefix(8)))",
            "\(t.callerAgent) → \(t.targetAgent) · \(t.statusLabel) (#\(t.task.prefix(8)))"
        )
    }

    private func primaryMessageSummaryText(_ msg: ConversationMessageRecord, linkedTask: DispatchTaskSummary?) -> String {
        let candidates: [String?] = [msg.summaryFull, msg.summary, linkedTask?.workSummaryFull, linkedTask?.workSummary]
        for raw in candidates {
            if let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty {
                let single = s
                    .replacingOccurrences(of: "\r\n", with: " ")
                    .replacingOccurrences(of: "\n", with: " ")
                    .replacingOccurrences(of: "\r", with: " ")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if !single.isEmpty { return single }
            }
        }
        return msg.messageId
    }

    /// 同名不同 ID 消歧：当多个不同规范身份组共享同一展示标题时，自动分配唯一短 ID 后缀（兼容长公共前缀如 caller-same-name-prefix-0/1 及 App/CLI 隔离标识）
    private func disambiguateGroupTitles(
        _ entries: [(key: String, title: String, fullId: String, shortFallback: String, transportTag: String?)]
    ) -> [String: String] {
        var byTitle: [String: [(key: String, title: String, fullId: String, shortFallback: String, transportTag: String?)]] = [:]
        for e in entries {
            byTitle[e.title, default: []].append(e)
        }
        var result: [String: String] = [:]
        for (_, peers) in byTitle {
            if peers.count <= 1 {
                if let only = peers.first { result[only.key] = only.title }
                continue
            }
            // 计算能严格区分所有碰撞 peers 的短 ID 标记
            let fullIds = peers.map(\.fullId)
            var prefixUnique = true
            var seenPref: Set<String> = []
            for fid in fullIds {
                let p = fid.isEmpty ? "" : String(fid.prefix(8))
                if p.isEmpty || !seenPref.insert(p).inserted {
                    prefixUnique = false
                    break
                }
            }

            var chosenSuffixLen = 0
            if !prefixUnique {
                for len in [4, 6, 8, 10, 12, 16, 24] {
                    var seen: Set<String> = []
                    var allOk = true
                    for fid in fullIds {
                        let s = fid.isEmpty ? "" : String(fid.suffix(min(len, fid.count)))
                        if s.isEmpty || !seen.insert(s).inserted {
                            allOk = false
                            break
                        }
                    }
                    if allOk {
                        chosenSuffixLen = len
                        break
                    }
                }
            }

            // 检查是否存在相同 fullId 但不同传输域（例如 App vs CLI 共享同会话 ID）
            var idCounts: [String: Int] = [:]
            for fid in fullIds where !fid.isEmpty { idCounts[fid, default: 0] += 1 }

            for peer in peers {
                var baseTitle = peer.title
                let tag: String
                if peer.fullId.isEmpty {
                    tag = peer.shortFallback.isEmpty ? String(peer.key.suffix(8)) : peer.shortFallback
                } else if prefixUnique {
                    tag = String(peer.fullId.prefix(8))
                } else if chosenSuffixLen > 0 {
                    let suf = String(peer.fullId.suffix(min(chosenSuffixLen, peer.fullId.count)))
                    tag = peer.fullId.count <= chosenSuffixLen ? peer.fullId : "…\(suf)"
                } else {
                    tag = peer.fullId
                }

                // 若原展示标题尾部已经带有被碰撞的 8 字符短前缀 ` (caller-s)`，平滑替换为消歧后的唯一标识，避免叠字
                if !peer.fullId.isEmpty {
                    let collidedShort = String(peer.fullId.prefix(peer.fullId.hasPrefix("sess_") ? 9 : 8))
                    let oldParen = " (\(collidedShort))"
                    if baseTitle.hasSuffix(oldParen) && tag != collidedShort {
                        baseTitle = String(baseTitle.dropLast(oldParen.count))
                    }
                }

                let extraTransport: String
                if !peer.fullId.isEmpty && (idCounts[peer.fullId] ?? 0) > 1, let tr = peer.transportTag, !tr.isEmpty {
                    extraTransport = " [\(tr)]"
                } else {
                    extraTransport = ""
                }

                if baseTitle.contains(tag) && extraTransport.isEmpty {
                    result[peer.key] = baseTitle
                } else {
                    result[peer.key] = "\(baseTitle) (\(tag))\(extraTransport)"
                }
            }
        }
        return result
    }

    private func makeWrappedDetailLabel(_ text: String, size: CGFloat = 11.0, weight: NSFont.Weight = .regular, color: NSColor = NSColor.white.withAlphaComponent(0.84), selectable: Bool = true) -> NSTextField {
        let lbl = NSTextField(wrappingLabelWithString: text)
        lbl.translatesAutoresizingMaskIntoConstraints = false
        lbl.font = .systemFont(ofSize: size, weight: weight)
        lbl.textColor = color
        lbl.isSelectable = selectable
        lbl.isEditable = false
        lbl.maximumNumberOfLines = 0
        lbl.lineBreakMode = .byWordWrapping
        lbl.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        lbl.setContentHuggingPriority(.required, for: .vertical)
        return lbl
    }

    /// 构建原位只读详情面板（零副作用、长文可选可滚、严格展示核验结果或缺失/失配原因、可复制任务 ID）
    private func buildReadOnlyDetailPanel(forKey key: String, expectedTaskId: String, approxWidth: CGFloat) -> NSView {
        let box = NSView()
        box.translatesAutoresizingMaskIntoConstraints = false
        box.wantsLayer = true
        box.layer?.cornerRadius = 8
        box.layer?.backgroundColor = NSColor.black.withAlphaComponent(0.22).cgColor
        box.layer?.borderColor = accentCyan.withAlphaComponent(0.22).cgColor
        box.layer?.borderWidth = 0.75
        box.identifier = NSUserInterfaceItemIdentifier("task-detail-panel:\(key)")

        let vStack = NSStackView()
        vStack.translatesAutoresizingMaskIntoConstraints = false
        vStack.orientation = .vertical
        vStack.alignment = .leading
        vStack.spacing = 6
        box.addSubview(vStack)

        NSLayoutConstraint.activate([
            vStack.topAnchor.constraint(equalTo: box.topAnchor, constant: 9),
            vStack.bottomAnchor.constraint(equalTo: box.bottomAnchor, constant: -9),
            vStack.leadingAnchor.constraint(equalTo: box.leadingAnchor, constant: 10),
            vStack.trailingAnchor.constraint(equalTo: box.trailingAnchor, constant: -10),
        ])

        guard let detail = loadedDetailByKey[key],
              (detail.isConversationMessageOnly || detail.resultVerification == .taskMismatch || detail.taskId == expectedTaskId) else {
            let loadingLbl = makeWrappedDetailLabel(
                L10n.t("正在只读加载并核验任务详情…", "Loading & verifying read-only task detail…"),
                size: 11.2,
                weight: .medium,
                color: accentCyan.withAlphaComponent(0.90),
                selectable: false
            )
            vStack.addArrangedSubview(loadingLbl)
            loadingLbl.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
            return box
        }

        // 1. 执行状态 · 投递状态 · 路由元数据（严禁将未提交残文或提交未知状态误标为待重试）
        let execStatusDisplay = L10n.taskStatusLabel(
            status: detail.executionStatus,
            deliveryState: detail.deliveryState,
            receiptVerified: detail.receiptVerified,
            receiptDetail: detail.receiptDetail,
            submitObserved: detail.submitObserved,
            autoResendAllowed: detail.autoResendAllowed,
            recoveryState: detail.recoveryState
        )
        let execText = detail.executionEvent.flatMap { $0.isEmpty ? nil : "\(execStatusDisplay) (\($0))" }
            ?? execStatusDisplay
        var deliveryText = L10n.deliveryStateLabel(
            detail.deliveryState,
            receiptVerified: detail.receiptVerified,
            receiptDetail: detail.receiptDetail,
            submitObserved: detail.submitObserved
        )
        if let ch = detail.wakeChannel, !ch.isEmpty {
            deliveryText += " · \(ch)"
        }
        if let rd = detail.receiptDetail, !rd.isEmpty {
            deliveryText += " (\(rd))"
        }
        let transportTag = detail.transport.map { " · \($0.uppercased())" } ?? ""
        let routeText = "\(detail.callerAgent) → \(detail.targetAgent)\(transportTag)"

        let statusMetaLine = makeWrappedDetailLabel(
            L10n.t(
                "执行状态：\(execText)   ·   投递状态：\(deliveryText)   ·   路由：\(routeText)",
                "Execution: \(execText)   ·   Delivery: \(deliveryText)   ·   Route: \(routeText)"
            ),
            size: 10.9,
            weight: .medium,
            color: NSColor.white.withAlphaComponent(0.88)
        )
        vStack.addArrangedSubview(statusMetaLine)
        statusMetaLine.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        // 2. 创建 / 更新 / 归档时间
        var timeParts: [String] = [
            L10n.t("创建：\(L10n.formattedTimestamp(detail.createdAt))", "Created: \(L10n.formattedTimestamp(detail.createdAt))"),
            L10n.t("更新：\(L10n.formattedTimestamp(detail.updatedAt))", "Updated: \(L10n.formattedTimestamp(detail.updatedAt))"),
        ]
        if let arch = detail.archivedAt, arch > 0 {
            timeParts.append(L10n.t("归档：\(L10n.formattedTimestamp(arch))", "Archived: \(L10n.formattedTimestamp(arch))"))
        }
        let timeLine = makeWrappedDetailLabel(
            timeParts.joined(separator: "   ·   "),
            size: 10.5,
            color: NSColor.white.withAlphaComponent(0.60)
        )
        vStack.addArrangedSubview(timeLine)
        timeLine.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        // 3. 任务 ID（可选择 + 一键复制）
        let idRow = NSView()
        idRow.translatesAutoresizingMaskIntoConstraints = false
        let idCaption = makeLabel(
            detail.isConversationMessageOnly ? L10n.t("消息 ID", "Message ID") : L10n.t("任务 ID", "Task ID"),
            size: 10.6,
            weight: .semibold,
            color: NSColor.white.withAlphaComponent(0.62)
        )
        idCaption.setContentHuggingPriority(.required, for: .horizontal)
        idCaption.setContentCompressionResistancePriority(.required, for: .horizontal)

        let displayIdValue = detail.isConversationMessageOnly ? (detail.messageId ?? detail.taskId) : detail.taskId
        let idField = NSTextField(labelWithString: displayIdValue)
        idField.translatesAutoresizingMaskIntoConstraints = false
        idField.font = .monospacedSystemFont(ofSize: 10.6, weight: .regular)
        idField.textColor = accentCyan.withAlphaComponent(0.95)
        idField.isSelectable = true
        idField.isEditable = false
        idField.usesSingleLineMode = true
        idField.lineBreakMode = .byTruncatingMiddle
        idField.toolTip = displayIdValue
        idField.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        let copyTag = copyIdActionMap.count + 1
        copyIdActionMap[copyTag] = displayIdValue
        let copyBtn = NSButton(title: L10n.t("复制 ID", "Copy ID"), target: self, action: #selector(handleCopyTaskId(_:)))
        copyBtn.translatesAutoresizingMaskIntoConstraints = false
        copyBtn.bezelStyle = .rounded
        copyBtn.controlSize = .mini
        copyBtn.tag = copyTag
        copyBtn.identifier = NSUserInterfaceItemIdentifier("copy-task-id:\(displayIdValue)")
        copyBtn.setContentHuggingPriority(.required, for: .horizontal)
        copyBtn.setContentCompressionResistancePriority(.required, for: .horizontal)

        idRow.addSubview(idCaption)
        idRow.addSubview(idField)
        idRow.addSubview(copyBtn)
        NSLayoutConstraint.activate([
            idRow.heightAnchor.constraint(equalToConstant: 22),
            idCaption.leadingAnchor.constraint(equalTo: idRow.leadingAnchor),
            idCaption.centerYAnchor.constraint(equalTo: idRow.centerYAnchor),
            idField.leadingAnchor.constraint(equalTo: idCaption.trailingAnchor, constant: 6),
            idField.centerYAnchor.constraint(equalTo: idRow.centerYAnchor),
            idField.trailingAnchor.constraint(lessThanOrEqualTo: copyBtn.leadingAnchor, constant: -8),
            copyBtn.trailingAnchor.constraint(equalTo: idRow.trailingAnchor),
            copyBtn.centerYAnchor.constraint(equalTo: idRow.centerYAnchor),
        ])
        vStack.addArrangedSubview(idRow)
        idRow.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        // 若存在关联对话/消息 ID，补一行只读追溯
        var extraIds: [String] = []
        if let cid = detail.conversationId, !cid.isEmpty {
            extraIds.append(L10n.t("对话：\(cid)", "Conversation: \(cid)"))
        }
        if !detail.isConversationMessageOnly, let mid = detail.messageId, !mid.isEmpty {
            extraIds.append(L10n.t("消息：\(mid)", "Message: \(mid)"))
        }
        if let replyTo = detail.replyToMessageId, !replyTo.isEmpty {
            extraIds.append(L10n.t("回复自：\(replyTo)", "Reply-To: \(replyTo)"))
        }
        if !extraIds.isEmpty {
            let traceLbl = makeWrappedDetailLabel(extraIds.joined(separator: "   ·   "), size: 10.3, color: NSColor.white.withAlphaComponent(0.55))
            vStack.addArrangedSubview(traceLbl)
            traceLbl.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
        }

        // 4. 真实指令 / 安全摘要（只读可选可滚）
        let instCap = makeLabel(
            L10n.instructionSourceLabel(detail.instructionSource),
            size: 10.8,
            weight: .semibold,
            color: NSColor.white.withAlphaComponent(0.75)
        )
        vStack.addArrangedSubview(instCap)
        instCap.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        let instContent = detail.instructionText.trimmingCharacters(in: .whitespacesAndNewlines)
        let instBox = ReadOnlyTextBoxView(
            text: instContent.isEmpty ? L10n.t("（无可用指令或安全摘要）", "(No instruction or safe summary available)") : instContent,
            approxWidth: max(220, approxWidth - 44),
            minHeight: 36,
            maxHeight: 145
        )
        instBox.identifier = NSUserInterfaceItemIdentifier("detail-instruction-box")
        vStack.addArrangedSubview(instBox)
        instBox.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        // 5. 可核验结果或显式不可验证/缺失/哈希失配/ACL 拒绝原因
        let verColor: NSColor
        switch detail.resultVerification {
        case .verified: verColor = accentGreen
        case .summaryOnly: verColor = accentCyan
        case .missing, .unavailable: verColor = accentAmber
        case .hashMismatch, .aclDenied, .taskMismatch: verColor = accentRed
        }
        let resCap = makeWrappedDetailLabel(
            L10n.verificationStatusLabel(detail.resultVerification),
            size: 10.8,
            weight: .semibold,
            color: verColor,
            selectable: false
        )
        vStack.addArrangedSubview(resCap)
        resCap.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        if detail.resultVerification == .verified, let resText = detail.resultText, !resText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let resBox = ReadOnlyTextBoxView(
                text: resText,
                approxWidth: max(220, approxWidth - 44),
                minHeight: 42,
                maxHeight: 190
            )
            resBox.identifier = NSUserInterfaceItemIdentifier("detail-result-box")
            vStack.addArrangedSubview(resBox)
            resBox.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
        } else {
            let noteText: String
            if let note = detail.verificationNote?.trimmingCharacters(in: .whitespacesAndNewlines), !note.isEmpty {
                noteText = note
            } else {
                switch detail.resultVerification {
                case .hashMismatch:
                    noteText = L10n.t("结果文件 SHA-256 与任务记录不一致，已按安全边界拒绝展示未核验正文。", "Result SHA-256 mismatch with task metadata; unverified body is hidden.")
                case .aclDenied:
                    noteText = L10n.t("当前对话参与方或任务归属核验未通过，已拒绝跨会话展示结果。", "Participant / ownership ACL check failed; cross-session content is hidden.")
                case .taskMismatch:
                    noteText = L10n.t("任务元数据中的 task ID 与目标不一致，已拦截防串单。", "Task metadata ID does not match requested task; blocked to prevent cross-task bleed.")
                case .missing:
                    noteText = L10n.t("未找到可读取的结果文件或任务目录。", "Result file or task directory not found.")
                case .summaryOnly:
                    noteText = L10n.t("该任务尚无独立结果正文，上方已展示脱敏安全摘要。", "No separate result body yet; safe summary is shown above.")
                case .unavailable, .verified:
                    noteText = L10n.t("当前无法独立核验结果正文，未从外部未派单会话读取替代内容。", "Result cannot be verified; no unowned external session content was fetched.")
                }
            }
            let noteLbl = makeWrappedDetailLabel(noteText, size: 10.7, color: verColor.withAlphaComponent(0.90))
            vStack.addArrangedSubview(noteLbl)
            noteLbl.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
        }

        // 6. 明确错误 / 退避 / 恢复原因
        if let err = detail.errorReason?.trimmingCharacters(in: .whitespacesAndNewlines), !err.isEmpty {
            let errCard = NSView()
            errCard.translatesAutoresizingMaskIntoConstraints = false
            errCard.wantsLayer = true
            errCard.layer?.cornerRadius = 6
            errCard.layer?.backgroundColor = accentRed.withAlphaComponent(0.11).cgColor
            errCard.layer?.borderColor = accentRed.withAlphaComponent(0.32).cgColor
            errCard.layer?.borderWidth = 0.7
            let errLbl = makeWrappedDetailLabel(
                L10n.t("错误 / 关注原因：\(err)", "Error / Attention Reason: \(err)"),
                size: 10.8,
                weight: .medium,
                color: accentAmber
            )
            errCard.addSubview(errLbl)
            NSLayoutConstraint.activate([
                errLbl.topAnchor.constraint(equalTo: errCard.topAnchor, constant: 6),
                errLbl.bottomAnchor.constraint(equalTo: errCard.bottomAnchor, constant: -6),
                errLbl.leadingAnchor.constraint(equalTo: errCard.leadingAnchor, constant: 8),
                errLbl.trailingAnchor.constraint(equalTo: errCard.trailingAnchor, constant: -8),
            ])
            vStack.addArrangedSubview(errCard)
            errCard.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
        }

        // 7. 只读与跳转精度诚实声明（桌面 App 绝不冒称精确定位到单条任务）
        let disclaimerText = detail.canPreciseJumpToTask
            ? L10n.t("只读详情 · 不会自动跳转、发送消息、消费结果或修改状态。", "Read-only detail · No jump, dispatch, inline consumption, or state mutation.")
            : L10n.t("只读详情 · 不会自动跳转或修改状态；桌面端「切到会话」仅切到对应会话窗口，不精确定位单条任务。", "Read-only detail · No automatic jump or state mutation; desktop 'Open Session' switches to the session window only, not a specific task.")
        let disclaimer = makeWrappedDetailLabel(disclaimerText, size: 10.0, color: NSColor.white.withAlphaComponent(0.46), selectable: false)
        vStack.addArrangedSubview(disclaimer)
        disclaimer.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

        return box
    }

    private func addReadControl(for alert: MonitorAlert?, in row: NSView, before cue: NSView) -> NSLayoutXAxisAnchor {
        guard let alert else { return cue.leadingAnchor }
        let read = monitorRead.isRead(alert)
        let title = read ? L10n.t("重新关注", "Mark unread") : L10n.t("标为已读", "Mark read")
        let button = MonitorReadButton(title: title, target: self, action: #selector(handleMonitorRead(_:)))
        button.alerts = [alert]
        button.markRead = !read
        button.identifier = NSUserInterfaceItemIdentifier("monitor-read:\(alert.key)")
        button.translatesAutoresizingMaskIntoConstraints = false
        button.isBordered = false
        button.font = .systemFont(ofSize: 11, weight: .medium)
        button.contentTintColor = read ? readTint : accentCyan
        button.toolTip = read ? L10n.t("恢复这条提醒", "Show this alert again")
            : L10n.t("只清除此提醒，任务状态不变", "Clear this alert without changing the task")
        button.setContentCompressionResistancePriority(.required, for: .horizontal)
        row.addSubview(button)
        NSLayoutConstraint.activate([
            button.trailingAnchor.constraint(equalTo: cue.leadingAnchor, constant: -10),
            button.centerYAnchor.constraint(equalTo: row.centerYAnchor),
            button.heightAnchor.constraint(greaterThanOrEqualToConstant: 24),
        ])
        return button.leadingAnchor
    }

    private func updateReadBatch(_ matches: [MonitorAlert]) {
        guard let button = markAllReadButton else { return }
        let unread = Set(matches.filter { !monitorRead.isRead($0) })
        let undo = unread.isEmpty && !lastReadBatch.isEmpty
        let filtered = taskStatusFilter != .all || !taskSearchQuery.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        button.alerts = undo ? lastReadBatch : unread
        button.markRead = !undo
        button.isEnabled = !button.alerts.isEmpty
        if undo {
            button.title = L10n.t("撤销已读", "Undo read")
            button.toolTip = L10n.t("恢复刚才清除的提醒", "Restore the alerts just cleared")
        } else {
            let label = filtered ? L10n.t("匹配项已读", "Mark read") : L10n.t("全部已读", "Mark all read")
            button.title = unread.isEmpty ? label : "\(label) (\(unread.count))"
            button.toolTip = L10n.t("将当前列表中符合条件的提醒标为已读，包括折叠的记录。不会归档或重试。",
                                    "Mark matching alerts in this list as read, including collapsed records. No archive or retry.")
        }
    }

    @objc private func handleMonitorRead(_ sender: MonitorReadButton) {
        guard let stack = taskStackView, !sender.alerts.isEmpty,
              sender === markAllReadButton || sender.isDescendant(of: stack) else { return }
        do {
            try monitorRead.setRead(sender.markRead, for: sender.alerts)
            lastReadBatch = sender === markAllReadButton && sender.markRead ? sender.alerts : []
            refreshTasksTab(tasks: recentTasksCache, force: true)
        } catch {
            taskSummaryLabel?.stringValue = L10n.t("未能保存已读状态，请重试", "Could not save read status. Try again.")
        }
    }

    private func buildTaskRowCard(task t: DispatchTaskSummary, index idx: Int, compact: Bool, showActions: Bool = false) -> NSView {
        let dKey = detailKey(forTask: t.task)
        let isDetailOpen = (expandedDetailKey == dKey)

        let card = makeCard()
        if isDetailOpen {
            card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.052).cgColor
            card.layer?.borderColor = accentCyan.withAlphaComponent(0.42).cgColor
            card.layer?.borderWidth = 0.95
        } else if compact {
            card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.032).cgColor
            card.layer?.borderColor = NSColor.white.withAlphaComponent(0.068).cgColor
        }

        let cardStack = NSStackView()
        cardStack.translatesAutoresizingMaskIntoConstraints = false
        cardStack.orientation = .vertical
        cardStack.alignment = .leading
        cardStack.spacing = 6
        card.addSubview(cardStack)

        let headerRow = ClickableCardView()
        headerRow.translatesAutoresizingMaskIntoConstraints = false
        headerRow.identifier = NSUserInterfaceItemIdentifier("task-row:\(t.task)")
        headerRow.normalBackground = NSColor.clear.cgColor
        headerRow.hoverBackground = NSColor.white.withAlphaComponent(0.055).cgColor
        headerRow.onClick = { [weak self] in
            self?.toggleTaskDetail(task: t)
        }

        let dot = NSView()
        dot.translatesAutoresizingMaskIntoConstraints = false
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 4
        dot.layer?.backgroundColor = taskDotColor(t).cgColor

        // 主行：具体工作摘要为主（清晰可读）
        let primaryText = primaryTaskSummaryText(for: t)
        let summaryLabel = makeLabel(primaryText, size: compact ? 12.4 : 13.0, weight: .semibold, color: .white)
        summaryLabel.maximumNumberOfLines = 1
        summaryLabel.lineBreakMode = .byTruncatingTail
        summaryLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        summaryLabel.toolTip = t.workSummaryFull ?? t.workSummary ?? primaryText

        // 辅行：状态（高亮着重点色） · 方向 · 时间 · 传输 · 编号（带尾部省略段落样式，确保 680 窄窗不硬裁切且优先可见状态/方向/时间）
        let groupTag = t.groupId.map { " [\($0)]" } ?? ""
        let archivedTag = t.isArchived ? L10n.t(" [已归档]", " [Archived]") : ""
        let statusSegment = "\(t.statusLabel)\(groupTag)\(archivedTag)"
        let metaRestParts: [String] = [
            "\(t.callerAgent) → \(t.targetAgent)",
            t.relativeTimeText.isEmpty ? nil : t.relativeTimeText,
            t.transport.map { $0.uppercased() },
            t.isMessage ? "#\(t.task.prefix(10))" : "#\(t.task.prefix(8))",
        ].compactMap { $0 }
        let truncPara = NSMutableParagraphStyle()
        truncPara.lineBreakMode = .byTruncatingTail
        let metaAttr = NSMutableAttributedString(
            string: statusSegment,
            attributes: [
                .font: NSFont.systemFont(ofSize: 10.8, weight: .semibold),
                .foregroundColor: taskDotColor(t),
                .paragraphStyle: truncPara,
            ]
        )
        if !metaRestParts.isEmpty {
            metaAttr.append(NSAttributedString(
                string: "  ·  " + metaRestParts.joined(separator: "  ·  "),
                attributes: [
                    .font: NSFont.systemFont(ofSize: 10.8, weight: .regular),
                    .foregroundColor: NSColor.white.withAlphaComponent(0.58),
                    .paragraphStyle: truncPara,
                ]
            ))
        }
        let metaLabel = makeLabel("", size: 10.8, color: NSColor.white.withAlphaComponent(0.58))
        metaLabel.attributedStringValue = metaAttr
        metaLabel.maximumNumberOfLines = 1
        metaLabel.lineBreakMode = .byTruncatingTail
        metaLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        let recoveryLabel: NSTextField?
        if let recText = t.displayRecoveryLine, !recText.isEmpty {
            let recColor: NSColor = t.recoveryState == "recovered_watching" ? accentCyan : readTint
            let rLbl = makeLabel(recText, size: 10.5, weight: .medium, color: recColor)
            rLbl.maximumNumberOfLines = 1
            rLbl.lineBreakMode = .byTruncatingTail
            rLbl.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            rLbl.toolTip = t.displayRecoveryTooltip ?? recText
            recoveryLabel = rLbl
        } else {
            recoveryLabel = nil
        }

        // 右侧明确展开入口提示
        let expandCue = makeLabel(
            isDetailOpen ? L10n.t("收起 ▾", "Hide ▾") : L10n.t("详情 ▸", "Detail ▸"),
            size: 10.6,
            weight: isDetailOpen ? .semibold : .medium,
            color: isDetailOpen ? accentCyan : NSColor.white.withAlphaComponent(0.54)
        )
        expandCue.alignment = .right
        expandCue.setContentHuggingPriority(.required, for: .horizontal)
        expandCue.setContentCompressionResistancePriority(.required, for: .horizontal)

        headerRow.addSubview(dot)
        headerRow.addSubview(summaryLabel)
        headerRow.addSubview(metaLabel)
        headerRow.addSubview(expandCue)
        if let recLbl = recoveryLabel { headerRow.addSubview(recLbl) }

        let rightAnchorTarget = addReadControl(for: TaskMonitorGrouping.alert(for: t), in: headerRow, before: expandCue)
        if showActions {
            let btnTitle = t.isArchived ? L10n.t("已归档", "Archived") : L10n.t("切到会话", "Open Session")
            let jumpTag = jumpTaskActionMap.count + 1
            jumpTaskActionMap[jumpTag] = (t, false)
            let focusBtn = NSButton(title: btnTitle, target: self, action: #selector(handleTaskActionButton(_:)))
            focusBtn.translatesAutoresizingMaskIntoConstraints = false
            focusBtn.bezelStyle = .rounded
            focusBtn.controlSize = .small
            focusBtn.isEnabled = !t.isArchived
            focusBtn.tag = jumpTag
            headerRow.addSubview(focusBtn)
            NSLayoutConstraint.activate([
                focusBtn.trailingAnchor.constraint(equalTo: headerRow.trailingAnchor, constant: -8),
                focusBtn.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),
                expandCue.trailingAnchor.constraint(equalTo: focusBtn.leadingAnchor, constant: -8),
                expandCue.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),
            ])
        } else {
            NSLayoutConstraint.activate([
                expandCue.trailingAnchor.constraint(equalTo: headerRow.trailingAnchor, constant: -10),
                expandCue.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),
            ])
        }

        var rowConstraints: [NSLayoutConstraint] = [
            dot.leadingAnchor.constraint(equalTo: headerRow.leadingAnchor, constant: 10),
            dot.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),
            dot.widthAnchor.constraint(equalToConstant: 8),
            dot.heightAnchor.constraint(equalToConstant: 8),

            summaryLabel.topAnchor.constraint(equalTo: headerRow.topAnchor, constant: 6),
            summaryLabel.leadingAnchor.constraint(equalTo: dot.trailingAnchor, constant: 9),
            summaryLabel.trailingAnchor.constraint(lessThanOrEqualTo: rightAnchorTarget, constant: -8),

            metaLabel.topAnchor.constraint(equalTo: summaryLabel.bottomAnchor, constant: 3),
            metaLabel.leadingAnchor.constraint(equalTo: summaryLabel.leadingAnchor),
            metaLabel.trailingAnchor.constraint(lessThanOrEqualTo: rightAnchorTarget, constant: -8),
        ]
        var minH: CGFloat = 44
        if let recLbl = recoveryLabel {
            minH += 15
            rowConstraints.append(contentsOf: [
                recLbl.topAnchor.constraint(equalTo: metaLabel.bottomAnchor, constant: 2),
                recLbl.leadingAnchor.constraint(equalTo: summaryLabel.leadingAnchor),
                recLbl.trailingAnchor.constraint(lessThanOrEqualTo: rightAnchorTarget, constant: -8),
                recLbl.bottomAnchor.constraint(equalTo: headerRow.bottomAnchor, constant: -6),
            ])
        } else {
            rowConstraints.append(metaLabel.bottomAnchor.constraint(equalTo: headerRow.bottomAnchor, constant: -6))
        }
        rowConstraints.append(headerRow.heightAnchor.constraint(greaterThanOrEqualToConstant: minH))
        NSLayoutConstraint.activate(rowConstraints)

        cardStack.addArrangedSubview(headerRow)
        headerRow.widthAnchor.constraint(equalTo: cardStack.widthAnchor).isActive = true

        if isDetailOpen {
            let approxW = max(280, (window?.contentView?.bounds.width ?? 820) - 290)
            let detailPanel = buildReadOnlyDetailPanel(forKey: dKey, expectedTaskId: t.task, approxWidth: approxW)
            cardStack.addArrangedSubview(detailPanel)
            detailPanel.widthAnchor.constraint(equalTo: cardStack.widthAnchor).isActive = true
        }

        NSLayoutConstraint.activate([
            cardStack.topAnchor.constraint(equalTo: card.topAnchor, constant: 4),
            cardStack.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: isDetailOpen ? -7 : -4),
            cardStack.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 4),
            cardStack.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -4),
        ])
        return card
    }

    private func buildConversationMessageRow(
        conversation conv: ConversationRecord,
        message msg: ConversationMessageRecord,
        linkedTask: DispatchTaskSummary?,
        fromName: String,
        toName: String
    ) -> NSView {
        let dKey = detailKey(forConversation: conv.conversationId, messageId: msg.messageId)
        let isDetailOpen = (expandedDetailKey == dKey)

        let card = makeCard()
        if isDetailOpen {
            card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.052).cgColor
            card.layer?.borderColor = accentCyan.withAlphaComponent(0.42).cgColor
            card.layer?.borderWidth = 0.95
        } else {
            card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.032).cgColor
            card.layer?.borderColor = NSColor.white.withAlphaComponent(0.068).cgColor
        }

        let cardStack = NSStackView()
        cardStack.translatesAutoresizingMaskIntoConstraints = false
        cardStack.orientation = .vertical
        cardStack.alignment = .leading
        cardStack.spacing = 6
        card.addSubview(cardStack)

        let headerRow = ClickableCardView()
        headerRow.translatesAutoresizingMaskIntoConstraints = false
        headerRow.identifier = NSUserInterfaceItemIdentifier("conv-msg-row:\(conv.conversationId):\(msg.messageId)")
        headerRow.normalBackground = NSColor.clear.cgColor
        headerRow.hoverBackground = NSColor.white.withAlphaComponent(0.055).cgColor
        headerRow.onClick = { [weak self] in
            self?.toggleConversationMessageDetail(conversation: conv, message: msg)
        }

        let dot = NSView()
        dot.translatesAutoresizingMaskIntoConstraints = false
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 4
        dot.layer?.backgroundColor = messageDotColor(msg, linkedTask: linkedTask).cgColor

        let bodyText = primaryMessageSummaryText(msg, linkedTask: linkedTask)
        let summaryLabel = makeLabel(bodyText, size: 12.2, weight: .semibold, color: .white)
        summaryLabel.maximumNumberOfLines = 1
        summaryLabel.lineBreakMode = .byTruncatingTail
        summaryLabel.toolTip = msg.summaryFull.isEmpty ? msg.messageId : msg.summaryFull
        summaryLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        let kindTag: String
        switch msg.kind {
        case "task_dispatch": kindTag = L10n.t("派任务", "Task")
        case "task_wake": kindTag = L10n.t("任务回传", "Wake")
        case "task_inline_result": kindTag = L10n.t("原请求返回", "Inline")
        case "notify": kindTag = L10n.t("提醒", "Notify")
        default: kindTag = L10n.t("消息", "Msg")
        }
        let statusText: String
        if let lt = linkedTask {
            statusText = lt.statusLabel
        } else if msg.receiptVerified {
            statusText = L10n.t("已实收", "Verified")
        } else if msg.deliveryState == "returned_inline" {
            statusText = L10n.t("已原请求返回", "Returned Inline")
        } else {
            statusText = L10n.taskStatusLabel(
                status: msg.status,
                deliveryState: msg.deliveryState,
                receiptVerified: msg.receiptVerified,
                receiptDetail: msg.receiptDetail.isEmpty ? nil : msg.receiptDetail,
                submitObserved: nil,
                autoResendAllowed: nil,
                recoveryState: nil
            )
        }
        let replyTag = msg.replyToMessageId.map { "↳ \($0.prefix(10))" }
        let taskTag = msg.taskId.map { "#\($0.prefix(8))" }
        let rel = L10n.relativeTime(max(msg.updatedAt, msg.createdAt))
        let metaRest = [
            "[\(kindTag)] \(fromName) → \(toName)",
            rel.isEmpty ? nil : rel,
            replyTag,
            taskTag,
        ].compactMap { $0 }.joined(separator: "  ·  ")

        let truncPara = NSMutableParagraphStyle()
        truncPara.lineBreakMode = .byTruncatingTail
        let metaAttr = NSMutableAttributedString(
            string: statusText,
            attributes: [
                .font: NSFont.systemFont(ofSize: 10.7, weight: .semibold),
                .foregroundColor: messageDotColor(msg, linkedTask: linkedTask),
                .paragraphStyle: truncPara,
            ]
        )
        metaAttr.append(NSAttributedString(
            string: "  ·  " + metaRest,
            attributes: [
                .font: NSFont.systemFont(ofSize: 10.7, weight: .regular),
                .foregroundColor: NSColor.white.withAlphaComponent(0.58),
                .paragraphStyle: truncPara,
            ]
        ))
        let metaLabel = makeLabel("", size: 10.7, color: NSColor.white.withAlphaComponent(0.58))
        metaLabel.attributedStringValue = metaAttr
        metaLabel.maximumNumberOfLines = 1
        metaLabel.lineBreakMode = .byTruncatingTail
        metaLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        let expandCue = makeLabel(
            isDetailOpen ? L10n.t("收起 ▾", "Hide ▾") : L10n.t("详情 ▸", "Detail ▸"),
            size: 10.5,
            weight: isDetailOpen ? .semibold : .medium,
            color: isDetailOpen ? accentCyan : NSColor.white.withAlphaComponent(0.54)
        )
        expandCue.setContentHuggingPriority(.required, for: .horizontal)
        expandCue.setContentCompressionResistancePriority(.required, for: .horizontal)

        let replyBtn = NSButton(title: L10n.t("回复", "Reply"), target: self, action: #selector(handleReplyConversationMessage(_:)))
        replyBtn.translatesAutoresizingMaskIntoConstraints = false
        replyBtn.bezelStyle = .rounded
        replyBtn.controlSize = .small
        replyBtn.identifier = NSUserInterfaceItemIdentifier("\(msg.messageId)|\(msg.toAgent):\(msg.toSession)")
        replyBtn.setContentHuggingPriority(.required, for: .horizontal)
        replyBtn.setContentCompressionResistancePriority(.required, for: .horizontal)

        headerRow.addSubview(dot)
        headerRow.addSubview(summaryLabel)
        headerRow.addSubview(metaLabel)
        headerRow.addSubview(expandCue)
        headerRow.addSubview(replyBtn)
        let textEnd = addReadControl(for: TaskMonitorGrouping.alert(for: msg, linked: linkedTask), in: headerRow, before: expandCue)

        NSLayoutConstraint.activate([
            headerRow.heightAnchor.constraint(greaterThanOrEqualToConstant: 44),
            dot.leadingAnchor.constraint(equalTo: headerRow.leadingAnchor, constant: 10),
            dot.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),
            dot.widthAnchor.constraint(equalToConstant: 8),
            dot.heightAnchor.constraint(equalToConstant: 8),

            replyBtn.trailingAnchor.constraint(equalTo: headerRow.trailingAnchor, constant: -8),
            replyBtn.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),

            expandCue.trailingAnchor.constraint(equalTo: replyBtn.leadingAnchor, constant: -8),
            expandCue.centerYAnchor.constraint(equalTo: headerRow.centerYAnchor),

            summaryLabel.topAnchor.constraint(equalTo: headerRow.topAnchor, constant: 6),
            summaryLabel.leadingAnchor.constraint(equalTo: dot.trailingAnchor, constant: 9),
            summaryLabel.trailingAnchor.constraint(lessThanOrEqualTo: textEnd, constant: -8),

            metaLabel.topAnchor.constraint(equalTo: summaryLabel.bottomAnchor, constant: 3),
            metaLabel.leadingAnchor.constraint(equalTo: summaryLabel.leadingAnchor),
            metaLabel.trailingAnchor.constraint(lessThanOrEqualTo: textEnd, constant: -8),
            metaLabel.bottomAnchor.constraint(equalTo: headerRow.bottomAnchor, constant: -6),
        ])

        cardStack.addArrangedSubview(headerRow)
        headerRow.widthAnchor.constraint(equalTo: cardStack.widthAnchor).isActive = true

        if isDetailOpen {
            let approxW = max(280, (window?.contentView?.bounds.width ?? 820) - 290)
            let detailPanel = buildReadOnlyDetailPanel(forKey: dKey, expectedTaskId: msg.taskId ?? msg.messageId, approxWidth: approxW)
            cardStack.addArrangedSubview(detailPanel)
            detailPanel.widthAnchor.constraint(equalTo: cardStack.widthAnchor).isActive = true
        }

        NSLayoutConstraint.activate([
            cardStack.topAnchor.constraint(equalTo: card.topAnchor, constant: 4),
            cardStack.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: isDetailOpen ? -7 : -4),
            cardStack.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 4),
            cardStack.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -4),
        ])
        return card
    }

    private func buildGroupHistoryFooter(
        groupKey: String,
        groupMode: String,
        shownCount: Int,
        totalMatchCount: Int,
        unmatchedRestCount: Int,
        showingRestDuringSearch: Bool
    ) -> NSView? {
        let remaining = max(0, totalMatchCount - shownCount)
        let canCollapse = shownCount > Self.defaultVisibleItemsPerGroup
        let hasSearchRest = unmatchedRestCount > 0 && !showingRestDuringSearch
        guard remaining > 0 || canCollapse || hasSearchRest else { return nil }

        let bar = NSView()
        bar.translatesAutoresizingMaskIntoConstraints = false
        var leftAnchor = bar.leadingAnchor
        var leadPad: CGFloat = 2

        if remaining > 0 {
            let title: String
            if remaining > Self.historyExpandStep {
                title = L10n.t("查看更早的 \(remaining) 条（+\(Self.historyExpandStep)）", "Show earlier (+\(Self.historyExpandStep) of \(remaining))")
            } else {
                title = L10n.t("查看更早的 \(remaining) 条", "Show \(remaining) earlier")
            }
            let tag = groupHistoryActionMap.count + 1
            groupHistoryActionMap[tag] = (groupKey, groupMode, true)
            let moreBtn = NSButton(title: title, target: self, action: #selector(handleGroupHistoryButton(_:)))
            moreBtn.translatesAutoresizingMaskIntoConstraints = false
            moreBtn.bezelStyle = .rounded
            moreBtn.controlSize = .small
            moreBtn.tag = tag
            moreBtn.identifier = NSUserInterfaceItemIdentifier("history-more:\(groupKey)")
            bar.addSubview(moreBtn)
            NSLayoutConstraint.activate([
                moreBtn.leadingAnchor.constraint(equalTo: leftAnchor, constant: leadPad),
                moreBtn.centerYAnchor.constraint(equalTo: bar.centerYAnchor),
            ])
            leftAnchor = moreBtn.trailingAnchor
            leadPad = 8
        }

        if canCollapse {
            let tag = groupHistoryActionMap.count + 1
            groupHistoryActionMap[tag] = (groupKey, groupMode, false)
            let collapseBtn = NSButton(
                title: L10n.t("收起较早记录", "Show latest 3"),
                target: self,
                action: #selector(handleGroupHistoryButton(_:))
            )
            collapseBtn.translatesAutoresizingMaskIntoConstraints = false
            collapseBtn.bezelStyle = .rounded
            collapseBtn.controlSize = .small
            collapseBtn.tag = tag
            collapseBtn.identifier = NSUserInterfaceItemIdentifier("history-collapse:\(groupKey)")
            bar.addSubview(collapseBtn)
            NSLayoutConstraint.activate([
                collapseBtn.leadingAnchor.constraint(equalTo: leftAnchor, constant: leadPad),
                collapseBtn.centerYAnchor.constraint(equalTo: bar.centerYAnchor),
            ])
            leftAnchor = collapseBtn.trailingAnchor
            leadPad = 8
        }

        if hasSearchRest {
            let hKey = historyStateKey(mode: groupMode, groupKey: groupKey)
            let tag = searchRestActionMap.count + 1
            searchRestActionMap[tag] = hKey
            let restBtn = NSButton(
                title: L10n.t("显示本组其余 \(unmatchedRestCount) 条", "Show \(unmatchedRestCount) other in group"),
                target: self,
                action: #selector(handleSearchRestButton(_:))
            )
            restBtn.translatesAutoresizingMaskIntoConstraints = false
            restBtn.bezelStyle = .rounded
            restBtn.controlSize = .small
            restBtn.tag = tag
            restBtn.identifier = NSUserInterfaceItemIdentifier("search-rest:\(groupKey)")
            bar.addSubview(restBtn)
            NSLayoutConstraint.activate([
                restBtn.leadingAnchor.constraint(equalTo: leftAnchor, constant: leadPad),
                restBtn.centerYAnchor.constraint(equalTo: bar.centerYAnchor),
            ])
        }

        NSLayoutConstraint.activate([
            bar.heightAnchor.constraint(equalToConstant: 26),
        ])
        return bar
    }

    private func buildEmptyCard(title: String, subtitle: String, showResetFilter: Bool = false) -> NSView {
        let emptyCard = makeCard()
        let t1 = makeLabel(title, size: 13.5, weight: .semibold, color: NSColor.white.withAlphaComponent(0.86))
        t1.alignment = .center
        let t2 = makeLabel(subtitle, size: 11.4, color: NSColor.white.withAlphaComponent(0.56))
        t2.alignment = .center
        t2.usesSingleLineMode = false
        t2.maximumNumberOfLines = 2
        t2.lineBreakMode = .byWordWrapping
        emptyCard.addSubview(t1)
        emptyCard.addSubview(t2)

        var constraints: [NSLayoutConstraint] = [
            t1.centerXAnchor.constraint(equalTo: emptyCard.centerXAnchor),
            t1.topAnchor.constraint(equalTo: emptyCard.topAnchor, constant: 20),
            t1.leadingAnchor.constraint(greaterThanOrEqualTo: emptyCard.leadingAnchor, constant: 16),
            t1.trailingAnchor.constraint(lessThanOrEqualTo: emptyCard.trailingAnchor, constant: -16),

            t2.centerXAnchor.constraint(equalTo: emptyCard.centerXAnchor),
            t2.topAnchor.constraint(equalTo: t1.bottomAnchor, constant: 7),
            t2.leadingAnchor.constraint(greaterThanOrEqualTo: emptyCard.leadingAnchor, constant: 16),
            t2.trailingAnchor.constraint(lessThanOrEqualTo: emptyCard.trailingAnchor, constant: -16),
        ]
        if showResetFilter {
            let resetBtn = NSButton(title: L10n.t("显示全部状态", "Show All Statuses"), target: self, action: #selector(handleResetStatusFilter))
            resetBtn.translatesAutoresizingMaskIntoConstraints = false
            resetBtn.bezelStyle = .rounded
            resetBtn.controlSize = .small
            emptyCard.addSubview(resetBtn)
            constraints.append(contentsOf: [
                resetBtn.centerXAnchor.constraint(equalTo: emptyCard.centerXAnchor),
                resetBtn.topAnchor.constraint(equalTo: t2.bottomAnchor, constant: 10),
                resetBtn.bottomAnchor.constraint(equalTo: emptyCard.bottomAnchor, constant: -16),
            ])
        } else {
            constraints.append(contentsOf: [
                emptyCard.heightAnchor.constraint(greaterThanOrEqualToConstant: 92),
                t2.bottomAnchor.constraint(lessThanOrEqualTo: emptyCard.bottomAnchor, constant: -18),
            ])
        }
        NSLayoutConstraint.activate(constraints)
        return emptyCard
    }

    private func ensureConversationsLoadedIfNeeded(forMode groupMode: String) -> [ConversationRecord] {
        guard groupMode == "conversation" else { return recentConversationsCache }
        if recentConversationsCache.isEmpty {
            let loaded = ConversationRecord.loadAll(limit: Int.max)
            if !loaded.isEmpty {
                recentConversationsCache = loaded
            }
            return loaded
        }
        return recentConversationsCache
    }

    private func updateTaskScopeButtons(lang: AppLang? = nil) {
        let groupMode = effectiveTaskGroupMode()
        let convs = ensureConversationsLoadedIfNeeded(forMode: groupMode)
        let counts = TaskMonitorGrouping.scopeCounts(tasks: recentTasksCache, conversations: convs, mode: groupMode, read: monitorRead)

        // 顶部未归档 / 已归档固定展示当前所选维度的唯一会话数（或唯一对话数），绝不受搜索与状态筛选干扰
        taskScopeControl?.setLabel(
            L10n.t("未归档 (\(counts.openGroupCount))", "Open (\(counts.openGroupCount))", lang: lang),
            forSegment: 0
        )
        taskScopeControl?.setLabel(
            L10n.t("已归档 (\(counts.archivedGroupCount))", "Archived (\(counts.archivedGroupCount))", lang: lang),
            forSegment: 1
        )
        taskScopeControl?.setWidth(0, forSegment: 0)
        taskScopeControl?.setWidth(0, forSegment: 1)
        taskScopeControl?.invalidateIntrinsicContentSize()
        taskScopeControl?.selectedSegment = showArchivedTasks ? 1 : 0
        taskScopeControl?.selectedSegmentBezelColor = showArchivedTasks ? modeControlBezel("notify") : modeControlBezel("app")

        if let filterSeg = taskStatusFilterControl {
            let showCounts = !showArchivedTasks
            filterSeg.setLabel(L10n.statusFilterLabel(.all, lang: lang), forSegment: 0)
            filterSeg.setLabel(L10n.statusFilterLabel(.active, count: showCounts ? counts.activeCount : 0, lang: lang), forSegment: 1)
            filterSeg.setLabel(L10n.statusFilterLabel(.attention, count: showCounts ? counts.attentionCount : 0, lang: lang), forSegment: 2)
            for idx in 0..<3 { filterSeg.setWidth(0, forSegment: idx) }
            filterSeg.invalidateIntrinsicContentSize()
            switch taskStatusFilter {
            case .all:
                filterSeg.selectedSegment = 0
                filterSeg.selectedSegmentBezelColor = modeControlBezel("app")
            case .active:
                filterSeg.selectedSegment = 1
                filterSeg.selectedSegmentBezelColor = modeControlBezel("tui")
            case .attention:
                filterSeg.selectedSegment = 2
                filterSeg.selectedSegmentBezelColor = modeControlBezel("notify")
            }
        }

        taskClearButton?.title = showArchivedTasks
            ? L10n.t("清空归档", "Purge Archived", lang: lang)
            : L10n.t("归档已完成", "Archive Done", lang: lang)
    }

    private func refreshTasksTab(tasks: [DispatchTaskSummary], force: Bool = false) {
        recentTasksCache = tasks
        let groupMode = effectiveTaskGroupMode()
        let allConvs = ensureConversationsLoadedIfNeeded(forMode: groupMode)
        updateTaskScopeButtons()
        // 必须先确认视图已挂载，绝不在 window == nil 后台预热阶段提前写入指纹导致首次打开空白
        guard let stack = taskStackView else { return }

        let counts = TaskMonitorGrouping.scopeCounts(tasks: recentTasksCache, conversations: allConvs, mode: groupMode, read: monitorRead)
        let query = taskSearchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        taskSearchField?.placeholderString = L10n.t("搜索关键词", "Search")

        let expandSig = groupExpandState.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value ? 1 : 0)" }.joined(separator: ",")
        let histSig = groupHistoryVisibleLimit.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value)" }.joined(separator: ",")
        let restSig = searchExpandedAllInGroup.sorted().joined(separator: ",")
        let detailSig: String = {
            guard let dk = expandedDetailKey else { return "none" }
            if let det = loadedDetailByKey[dk] {
                return "\(dk):\(det.requestToken):\(det.resultVerification.rawValue):\(det.updatedAt)"
            }
            return "\(dk):loading:\(currentDetailLoadToken)"
        }()

        // 若当前展开的是任务详情且底层任务状态/更新时间已变化，静默后台重拉只读详情（保持原位展开不闪烁）
        if let dk = expandedDetailKey, dk.hasPrefix("task:"),
           let existingDetail = loadedDetailByKey[dk],
           detailLoaderOverrideForTesting == nil,
           let liveTask = recentTasksCache.first(where: { detailKey(forTask: $0.task) == dk }),
           (liveTask.updatedAt != existingDetail.updatedAt || liveTask.status != existingDetail.executionStatus) {
            currentDetailLoadToken &+= 1
            let token = currentDetailLoadToken
            let tid = liveTask.task
            let expectedConv = liveTask.conversationId
            detailLoadQueue.async { [weak self] in
                let fresh = DispatchTaskSummary.loadTaskDetailReadOnly(
                    taskId: tid,
                    requestToken: token,
                    expectedConversationId: expectedConv
                )
                DispatchQueue.main.async {
                    self?.applyLoadedTaskDetail(fresh, forKey: dk, expectedTaskId: tid)
                }
            }
        }

        // 重建每轮视图的按钮动作映射
        func resetActionMaps() {
            groupArchiveActionMap.removeAll(keepingCapacity: true)
            groupHistoryActionMap.removeAll(keepingCapacity: true)
            searchRestActionMap.removeAll(keepingCapacity: true)
            copyIdActionMap.removeAll(keepingCapacity: true)
            jumpTaskActionMap.removeAll(keepingCapacity: true)
        }

        let savedScrollOrigin = taskScrollView?.contentView.bounds.origin
        func restoreScrollOrigin() {
            if let sv = taskScrollView, let origin = savedScrollOrigin, origin.y > 0 {
                sv.documentView?.layoutSubtreeIfNeeded()
                let docH = sv.documentView?.bounds.height ?? 0
                let visH = sv.contentView.bounds.height
                let maxY = max(0, docH - visH)
                let clampedY = min(origin.y, maxY)
                sv.contentView.scroll(to: NSPoint(x: 0, y: clampedY))
                sv.reflectScrolledClipView(sv.contentView)
            }
        }

        // ============================================================
        // 视图 1：按对话（严格按归档范围切分、支持组头折叠/归档/恢复、最近 3 条与展开、状态筛选、关键词精准命中、原位只读详情与回复）
        // ============================================================
        if groupMode == "conversation" {
            let scopedConvs = TaskMonitorGrouping.scopedConversations(
                conversations: allConvs,
                tasks: recentTasksCache,
                archived: showArchivedTasks,
                read: monitorRead
            )
            func cachedConvParticipantTitle(_ agent: String, _ session: String) -> String {
                let k = "\(agent):\(session)"
                if let cached = conversationParticipantTitlesCache[k], !cached.isEmpty {
                    return cached
                }
                return DispatchTaskSummary.resolveParticipantDisplayTitleCachedOnly(agent: agent, sessionId: session)
            }
            let convFp = "conv|\(L10n.current.rawValue)|arch=\(showArchivedTasks ? 1 : 0)|f=\(taskStatusFilter.rawValue)|q=\(query)|exp=\(expandSig)|h=\(histSig)|r=\(restSig)|d=\(detailSig)|fe=\(renderForceExpandGroups ? 1 : 0):\(renderForceExpandHistory ? 1 : 0)|"
                + scopedConvs.map { g in
                    let pSig = g.conversation.participants.map { cachedConvParticipantTitle($0.agent, $0.session) }.joined(separator: ",")
                    let alerts = g.messages.compactMap { TaskMonitorGrouping.alert(for: $0, linked: g.linkedTasksByMessageId[$0.messageId]) }
                    let alertSig = alerts.map { "\($0.key)=\($0.revision)" }.joined(separator: ",")
                    return "\(g.groupKey):\(g.latestUpdatedAt):\(g.messages.count):\(g.activeCount):\(g.attentionCount):\(pSig):\(alertSig)"
                }.joined(separator: ";")
            if !force && convFp == lastRenderedTasksFingerprint {
                return
            }
            lastRenderedTasksFingerprint = convFp
            defer { restoreScrollOrigin() }

            resetActionMaps()
            displayedTasksCache = recentTasksCache.filter { showArchivedTasks ? $0.isSynapseArchived : !$0.isSynapseArchived }
            for view in stack.arrangedSubviews {
                stack.removeArrangedSubview(view)
                view.removeFromSuperview()
            }

            let totalGroups = showArchivedTasks ? counts.archivedGroupCount : counts.openGroupCount
            let totalItems = showArchivedTasks ? counts.archivedItemCount : counts.openItemCount
            let filterActive = (taskStatusFilter != .all)

            func msgMatchesStatus(_ msg: ConversationMessageRecord, linked: DispatchTaskSummary?) -> Bool {
                switch taskStatusFilter {
                case .all: return true
                case .active: return isConversationMessageActive(msg, linkedTask: linked)
                case .attention: return monitorRead.needsAttention(TaskMonitorGrouping.alert(for: msg, linked: linked))
                }
            }
            func msgMatchesQuery(_ msg: ConversationMessageRecord, linked: DispatchTaskSummary?, conv: ConversationRecord) -> Bool {
                guard !query.isEmpty else { return true }
                let fields: [String?] = [
                    msg.summary, msg.summaryFull, msg.messageId, msg.taskId,
                    msg.fromAgent, msg.toAgent, msg.fromSession, msg.toSession,
                    linked?.workSummary, linked?.workSummaryFull, linked?.status, linked?.statusLabel,
                ]
                return fields.contains { ($0 ?? "").lowercased().contains(query) }
            }
            func convHeaderMatchesQuery(_ conv: ConversationRecord) -> Bool {
                guard !query.isEmpty else { return true }
                if conv.topic.lowercased().contains(query) || conv.conversationId.lowercased().contains(query) {
                    return true
                }
                return conv.participants.contains { p in
                    p.agent.lowercased().contains(query)
                        || p.session.lowercased().contains(query)
                        || cachedConvParticipantTitle(p.agent, p.session).lowercased().contains(query)
                }
            }

            struct RenderedConvGroup {
                let scoped: ConversationScopedGroup
                let matchedMessages: [ConversationMessageRecord]
                let allStatusMessages: [ConversationMessageRecord]
                let isSubsetSearch: Bool
            }

            var renderedConvs: [RenderedConvGroup] = []
            for sg in scopedConvs {
                let statusFiltered = sg.messages.filter { msgMatchesStatus($0, linked: sg.linkedTasksByMessageId[$0.messageId]) }
                if statusFiltered.isEmpty { continue }
                if query.isEmpty {
                    renderedConvs.append(RenderedConvGroup(scoped: sg, matchedMessages: statusFiltered, allStatusMessages: statusFiltered, isSubsetSearch: false))
                } else {
                    let msgHits = statusFiltered.filter { msgMatchesQuery($0, linked: sg.linkedTasksByMessageId[$0.messageId], conv: sg.conversation) }
                    if !msgHits.isEmpty {
                        renderedConvs.append(RenderedConvGroup(
                            scoped: sg,
                            matchedMessages: msgHits,
                            allStatusMessages: statusFiltered,
                            isSubsetSearch: msgHits.count < statusFiltered.count
                        ))
                    } else if convHeaderMatchesQuery(sg.conversation) {
                        renderedConvs.append(RenderedConvGroup(scoped: sg, matchedMessages: statusFiltered, allStatusMessages: statusFiltered, isSubsetSearch: false))
                    }
                }
            }

            updateReadBatch(renderedConvs.flatMap { group in
                group.matchedMessages.compactMap { message in
                    TaskMonitorGrouping.alert(for: message, linked: group.scoped.linkedTasksByMessageId[message.messageId])
                }
            })
            let matchedItemsTotal = renderedConvs.reduce(0) { $0 + $1.matchedMessages.count }
            let summaryText = L10n.monitorSummary(
                groups: totalGroups,
                items: totalItems,
                active: counts.activeCount,
                attention: counts.attentionCount,
                isConversation: true,
                isArchived: showArchivedTasks,
                matchedGroups: renderedConvs.count,
                matchedItems: matchedItemsTotal,
                searchQuery: taskSearchQuery,
                filterActive: filterActive
            )
            taskSummaryLabel?.stringValue = summaryText
            taskSummaryLabel?.toolTip = summaryText

            if renderedConvs.isEmpty {
                let emptyTitle: String
                let emptySub: String
                if !query.isEmpty || filterActive {
                    emptyTitle = L10n.t("当前筛选条件下没有匹配的对话消息", "No matching conversation messages")
                    emptySub = L10n.t("顶部计数仍反映本范围全部对话总数；清空关键词或切回「全部」可查看完整记录。", "Top counts reflect total conversations; clear search or switch back to All.")
                } else if showArchivedTasks {
                    emptyTitle = L10n.t("暂无已归档多轮对话", "No Archived Conversations")
                    emptySub = L10n.t("归档对话后，历史消息会安全收纳在这里并可按对话恢复。", "Archived conversations appear here and can be restored anytime.")
                } else {
                    emptyTitle = L10n.t("暂无未归档多轮对话", "No Open Conversations")
                    emptySub = L10n.t("无关联对话的旧任务仍保留在「按目标会话 / 按源会话」视图中。", "Unlinked legacy tasks remain available in By Target Session / By Source Session.")
                }
                let card = buildEmptyCard(title: emptyTitle, subtitle: emptySub, showResetFilter: filterActive)
                stack.addArrangedSubview(card)
                card.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
                return
            }

            let titleEntries = renderedConvs.map { rc -> (key: String, title: String, fullId: String, shortFallback: String, transportTag: String?) in
                let conv = rc.scoped.conversation
                let partNames = conv.participants.map { cachedConvParticipantTitle($0.agent, $0.session) }.joined(separator: " ↔ ")
                let baseTitle = conv.topic.isEmpty ? (partNames.isEmpty ? conv.conversationId : partNames) : conv.topic
                return (rc.scoped.groupKey, baseTitle, conv.conversationId, String(conv.conversationId.suffix(8)), nil)
            }
            let disambiguatedTitles = disambiguateGroupTitles(titleEntries)

            for (gIdx, rc) in renderedConvs.enumerated() {
                let sg = rc.scoped
                let conv = sg.conversation
                let key = sg.groupKey
                let defaultExpanded = (gIdx == 0 && !showArchivedTasks)
                let forceOpen = renderForceExpandGroups || !query.isEmpty || filterActive
                let isCollapsed = forceOpen ? false : !(groupExpandState[groupStateKey(key)] ?? defaultExpanded)

                let groupBox = makeCard()
                let vStack = NSStackView()
                vStack.translatesAutoresizingMaskIntoConstraints = false
                vStack.orientation = .vertical
                vStack.alignment = .leading
                vStack.spacing = 6
                groupBox.addSubview(vStack)

                let header = ClickableCardView()
                header.translatesAutoresizingMaskIntoConstraints = false
                header.identifier = NSUserInterfaceItemIdentifier("group-header:\(key)")
                header.onClick = { [weak self] in
                    guard let self else { return }
                    self.setGroupExpanded(key, isCollapsed)
                    self.refreshTasksTab(tasks: self.recentTasksCache, force: true)
                }

                let chevron = makeLabel(isCollapsed ? "▸" : "▾", size: 12, weight: .bold, color: NSColor.white.withAlphaComponent(0.66))
                let badge = ConversationBadgeView()
                badge.accent = sg.activeCount > 0 ? accentCyan : (sg.attentionCount > 0 ? accentAmber : accentGreen)

                let displayTitle = disambiguatedTitles[key] ?? (conv.topic.isEmpty ? conv.conversationId : conv.topic)
                let gTitleLbl = makeLabel(displayTitle, size: 13.2, weight: .semibold)
                let partNames = conv.participants.map { cachedConvParticipantTitle($0.agent, $0.session) }.joined(separator: " ↔ ")
                let countText = L10n.groupHeaderSummary(
                    total: sg.messages.count,
                    active: sg.activeCount,
                    attention: sg.attentionCount,
                    isConversation: true,
                    matched: (filterActive || !query.isEmpty) ? rc.matchedMessages.count : nil
                )
                let latestRel = L10n.relativeTime(sg.latestUpdatedAt)
                let latestText = latestRel.isEmpty ? nil : L10n.t("最近交互 \(latestRel)", "Last \(latestRel)")
                let gSubLbl = groupSubtitle(
                    [countText, latestText, partNames.isEmpty ? nil : partNames].compactMap { $0 }.joined(separator: "  ·  "),
                    active: sg.activeCount, attention: sg.attentionCount
                )
                header.toolTip = "\(conv.conversationId)\n\(partNames)"

                let archTag = groupArchiveActionMap.count + 1
                groupArchiveActionMap[archTag] = GroupArchiveActionInfo(
                    groupKey: key,
                    groupMode: "conversation",
                    targetArchived: !showArchivedTasks,
                    scopeArchived: showArchivedTasks,
                    isConversation: true,
                    conversationId: conv.conversationId
                )
                let archBtn = NSButton(
                    title: showArchivedTasks ? L10n.t("恢复", "Restore") : L10n.t("归档", "Archive"),
                    target: self,
                    action: #selector(handleToggleGroupArchive(_:))
                )
                archBtn.translatesAutoresizingMaskIntoConstraints = false
                archBtn.bezelStyle = .rounded
                archBtn.controlSize = .small
                archBtn.isEnabled = showArchivedTasks || sg.activeCount == 0
                archBtn.toolTip = (!showArchivedTasks && sg.activeCount > 0)
                    ? L10n.t("对话内仍有运行中的任务，结束后才能归档", "Conversation still has active tasks")
                    : nil
                archBtn.tag = archTag
                archBtn.identifier = NSUserInterfaceItemIdentifier("group-archive:\(key)")

                header.addSubview(chevron)
                header.addSubview(badge)
                header.addSubview(gTitleLbl)
                header.addSubview(gSubLbl)
                header.addSubview(archBtn)

                NSLayoutConstraint.activate([
                    header.heightAnchor.constraint(equalToConstant: 44),
                    chevron.leadingAnchor.constraint(equalTo: header.leadingAnchor, constant: 4),
                    chevron.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                    chevron.widthAnchor.constraint(equalToConstant: 14),

                    badge.leadingAnchor.constraint(equalTo: chevron.trailingAnchor, constant: 8),
                    badge.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                    badge.widthAnchor.constraint(equalToConstant: 24),
                    badge.heightAnchor.constraint(equalToConstant: 24),

                    archBtn.trailingAnchor.constraint(equalTo: header.trailingAnchor, constant: -4),
                    archBtn.centerYAnchor.constraint(equalTo: header.centerYAnchor),

                    gTitleLbl.topAnchor.constraint(equalTo: header.topAnchor, constant: 6),
                    gTitleLbl.leadingAnchor.constraint(equalTo: badge.trailingAnchor, constant: 9),
                    gTitleLbl.trailingAnchor.constraint(lessThanOrEqualTo: archBtn.leadingAnchor, constant: -10),

                    gSubLbl.topAnchor.constraint(equalTo: gTitleLbl.bottomAnchor, constant: 2),
                    gSubLbl.leadingAnchor.constraint(equalTo: gTitleLbl.leadingAnchor),
                    gSubLbl.trailingAnchor.constraint(lessThanOrEqualTo: archBtn.leadingAnchor, constant: -10),
                ])

                vStack.addArrangedSubview(header)
                header.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

                if !isCollapsed {
                    let hKey = historyStateKey(mode: "conversation", groupKey: key)
                    let showRest = rc.isSubsetSearch && searchExpandedAllInGroup.contains(hKey)
                    let sourceMsgs = showRest ? rc.allStatusMessages : rc.matchedMessages
                    let visibleCount: Int
                    if renderForceExpandHistory || filterActive {
                        visibleCount = sourceMsgs.count
                    } else {
                        let cap = groupHistoryVisibleLimit[hKey] ?? Self.defaultVisibleItemsPerGroup
                        visibleCount = min(sourceMsgs.count, cap)
                    }
                    let slice = Array(sourceMsgs.prefix(visibleCount))
                    for msg in slice {
                        let fromName = cachedConvParticipantTitle(msg.fromAgent, msg.fromSession)
                        let toName = cachedConvParticipantTitle(msg.toAgent, msg.toSession)
                        let row = buildConversationMessageRow(
                            conversation: conv,
                            message: msg,
                            linkedTask: sg.linkedTasksByMessageId[msg.messageId],
                            fromName: fromName,
                            toName: toName
                        )
                        vStack.addArrangedSubview(row)
                        row.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
                    }
                    let unmatchedRest = rc.isSubsetSearch ? max(0, rc.allStatusMessages.count - rc.matchedMessages.count) : 0
                    if let footer = buildGroupHistoryFooter(
                        groupKey: key,
                        groupMode: "conversation",
                        shownCount: slice.count,
                        totalMatchCount: sourceMsgs.count,
                        unmatchedRestCount: unmatchedRest,
                        showingRestDuringSearch: showRest
                    ) {
                        vStack.addArrangedSubview(footer)
                        footer.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
                    }
                }

                NSLayoutConstraint.activate([
                    vStack.topAnchor.constraint(equalTo: groupBox.topAnchor, constant: 8),
                    vStack.bottomAnchor.constraint(equalTo: groupBox.bottomAnchor, constant: -8),
                    vStack.leadingAnchor.constraint(equalTo: groupBox.leadingAnchor, constant: 10),
                    vStack.trailingAnchor.constraint(equalTo: groupBox.trailingAnchor, constant: -10),
                ])
                stack.addArrangedSubview(groupBox)
                groupBox.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
            return
        }

        // ============================================================
        // 视图 2：按目标会话 / 按源会话（严格使用 TaskMonitorGrouping.canonicalGroupKey）
        // ============================================================
        let scopeTasks = tasks.filter { showArchivedTasks ? $0.isSynapseArchived : !$0.isSynapseArchived }
        let filterActive = (taskStatusFilter != .all)

        func taskMatchesStatus(_ t: DispatchTaskSummary) -> Bool {
            switch taskStatusFilter {
            case .all: return true
            case .active: return t.isActive
            case .attention: return monitorRead.needsAttention(TaskMonitorGrouping.alert(for: t))
            }
        }
        func taskMatchesQuery(_ t: DispatchTaskSummary) -> Bool {
            guard !query.isEmpty else { return true }
            let fields: [String?] = [
                t.workSummaryFull, t.workSummary, t.promptPreview,
                t.task, t.status, t.statusLabel, t.recoveryReason,
                t.sessionTitle, t.callerTitle, t.displayTargetSessionTitle, t.displayCallerSessionTitle,
                t.targetAgent, t.callerAgent, t.targetSession, t.callerSession,
                t.conversationId, t.messageId,
            ]
            return fields.contains { ($0 ?? "").lowercased().contains(query) }
        }

        let fp = "\(L10n.current.rawValue)|m=\(groupMode)|arch=\(showArchivedTasks ? 1 : 0)|f=\(taskStatusFilter.rawValue)|q=\(query)|exp=\(expandSig)|h=\(histSig)|r=\(restSig)|d=\(detailSig)|fe=\(renderForceExpandGroups ? 1 : 0):\(renderForceExpandHistory ? 1 : 0)|"
            + scopeTasks.map { "\($0.task):\($0.status):\($0.updatedAt):\($0.isArchived ? 1 : 0):\($0.synapseArchivedAt ?? 0):\($0.sessionTitle ?? ""):\($0.callerTitle ?? ""):\($0.workSummary ?? ""):\($0.recoveryState ?? ""):\($0.recoveryReason ?? ""):\($0.isProcessPaused ? 1 : 0):\($0.isProcessExited ? 1 : 0):\($0.alertRevision)" }.joined(separator: ";")
        if !force && fp == lastRenderedTasksFingerprint {
            return
        }
        lastRenderedTasksFingerprint = fp
        defer { restoreScrollOrigin() }

        resetActionMaps()
        for view in stack.arrangedSubviews {
            stack.removeArrangedSubview(view)
            view.removeFromSuperview()
        }

        struct SessionGroup {
            let key: String
            let title: String
            let subtitle: String
            let fullSessionId: String
            let shortFallbackId: String
            let transportTag: String?
            let agentForIcon: String
            let appForIcon: String
            let isExternalArchived: Bool
            var allItems: [DispatchTaskSummary]
        }

        var groupOrder: [String] = []
        var groupMap: [String: SessionGroup] = [:]

        for t in scopeTasks {
            let gKey = TaskMonitorGrouping.canonicalGroupKey(for: t, mode: groupMode)
            if var existing = groupMap[gKey] {
                existing.allItems.append(t)
                groupMap[gKey] = existing
            } else {
                let gTitle: String
                let gSub: String
                let fullSid: String
                let shortFallback: String
                let trTag: String?
                let iconAgent: String
                let iconApp: String
                let extArch: Bool

                if groupMode == "caller" {
                    fullSid = t.callerSession
                    shortFallback = t.shortCallerSession.isEmpty ? "local" : t.shortCallerSession
                    gTitle = t.displayCallerSessionTitle
                    gSub = t.callerAgent == "cli"
                        ? L10n.t("终端直连发起", "Dispatched via Terminal CLI")
                        : L10n.t("源会话 · \(t.callerAgent) (\(shortFallback))", "Source · \(t.callerAgent) (\(shortFallback))")
                    trTag = nil
                    iconAgent = t.callerAgent
                    iconApp = SynapseConfigStore.currentApp(for: t.callerAgent)
                    extArch = false
                } else {
                    fullSid = t.targetSession
                    shortFallback = t.shortTargetSession.isEmpty ? "#\(t.task.prefix(8))" : t.shortTargetSession
                    let resolvedName = t.displayTargetSessionTitle
                    let archTag = t.isArchived ? L10n.t(" [已归档]", " [Archived]") : ""
                    gTitle = "\(resolvedName)\(archTag)"
                    if t.isProtocolCLI {
                        let tr = (t.transport ?? "cli").uppercased()
                        trTag = tr
                        gSub = t.shortTargetSession.isEmpty
                            ? "\(t.targetAgent) · \(tr) · #\(t.task.prefix(8))"
                            : "\(t.targetAgent) · \(tr) (\(t.shortTargetSession))"
                    } else {
                        trTag = "App"
                        gSub = t.shortTargetSession.isEmpty
                            ? "\(t.targetAgent) · #\(t.task.prefix(8))"
                            : L10n.t("\(t.targetAgent) · 会话 \(t.shortTargetSession)", "\(t.targetAgent) · Session \(t.shortTargetSession)")
                    }
                    iconAgent = t.targetAgent
                    iconApp = t.targetAppName
                    extArch = t.isArchived
                }

                groupOrder.append(gKey)
                groupMap[gKey] = SessionGroup(
                    key: gKey,
                    title: gTitle,
                    subtitle: gSub,
                    fullSessionId: fullSid,
                    shortFallbackId: shortFallback,
                    transportTag: trTag,
                    agentForIcon: iconAgent,
                    appForIcon: iconApp,
                    isExternalArchived: extArch,
                    allItems: [t]
                )
            }
        }

        // 每组内按最新在前排序（updatedAt 降序，同秒按 task ID 稳定排序）
        for key in groupOrder {
            if var g = groupMap[key] {
                g.allItems.sort { a, b in
                    if a.updatedAt != b.updatedAt { return a.updatedAt > b.updatedAt }
                    return a.task < b.task
                }
                groupMap[key] = g
            }
        }
        // 分组按最近交互时间降序排列（同秒按 canonical groupKey 稳定排序）
        groupOrder.sort { k1, k2 in
            let t1 = groupMap[k1]?.allItems.first?.updatedAt ?? 0
            let t2 = groupMap[k2]?.allItems.first?.updatedAt ?? 0
            if t1 != t2 { return t1 > t2 }
            return k1 < k2
        }

        struct RenderedSessionGroup {
            let group: SessionGroup
            let matchedItems: [DispatchTaskSummary]
            let allStatusItems: [DispatchTaskSummary]
            let isSubsetSearch: Bool
        }

        var renderedGroups: [RenderedSessionGroup] = []
        var flatDisplayed: [DispatchTaskSummary] = []

        for key in groupOrder {
            guard let g = groupMap[key] else { continue }
            let statusItems = g.allItems.filter(taskMatchesStatus)
            if statusItems.isEmpty { continue }
            if query.isEmpty {
                renderedGroups.append(RenderedSessionGroup(group: g, matchedItems: statusItems, allStatusItems: statusItems, isSubsetSearch: false))
                flatDisplayed.append(contentsOf: statusItems)
            } else {
                let hits = statusItems.filter(taskMatchesQuery)
                if !hits.isEmpty {
                    renderedGroups.append(RenderedSessionGroup(
                        group: g,
                        matchedItems: hits,
                        allStatusItems: statusItems,
                        isSubsetSearch: hits.count < statusItems.count
                    ))
                    flatDisplayed.append(contentsOf: hits)
                }
            }
        }
        displayedTasksCache = flatDisplayed
        updateReadBatch(flatDisplayed.compactMap { TaskMonitorGrouping.alert(for: $0) })

        // 摘要栏始终展示未受筛选/折叠/最近 3 条影响的完整维度统计，并在筛选或搜索时附加清晰命中提示
        let totalGroups = showArchivedTasks ? counts.archivedGroupCount : counts.openGroupCount
        let totalItems = showArchivedTasks ? counts.archivedItemCount : counts.openItemCount
        let summaryText = L10n.monitorSummary(
            groups: totalGroups,
            items: totalItems,
            active: counts.activeCount,
            attention: counts.attentionCount,
            isConversation: false,
            isArchived: showArchivedTasks,
            matchedGroups: renderedGroups.count,
            matchedItems: flatDisplayed.count,
            searchQuery: taskSearchQuery,
            filterActive: filterActive
        )
        taskSummaryLabel?.stringValue = summaryText
        taskSummaryLabel?.toolTip = summaryText

        if renderedGroups.isEmpty {
            let emptyTitle: String
            let emptySub: String
            if !query.isEmpty || filterActive {
                emptyTitle = L10n.t("当前筛选条件下没有匹配的任务", "No matching tasks for current filter")
                emptySub = L10n.t("顶部计数仍反映本范围全部会话总数；清空关键词或切回「全部」可查看完整记录。", "Top counts reflect total sessions; clear search or switch back to All.")
            } else if showArchivedTasks {
                emptyTitle = L10n.t("暂无已归档派单", "No Archived Dispatches")
                emptySub = L10n.t("点击未归档列表中的「归档」或「归档已完成」后，历史记录会安全收纳在这里，随时可按会话恢复。", "Archived dispatches are safely stored here and can be restored per session anytime.")
            } else {
                emptyTitle = L10n.t("暂无跨 Agent 派单记录", "No Cross-Agent Dispatches Yet")
                emptySub = L10n.t("当 AGY / Codex / ZCode / Claude 通过 synapse 互相派单时，神经信号与任务会实时出现在这里。", "Live tasks and synaptic arcs appear here whenever AGY, Codex, ZCode, or Claude dispatch via synapse.")
            }
            let emptyCard = buildEmptyCard(title: emptyTitle, subtitle: emptySub, showResetFilter: filterActive)
            stack.addArrangedSubview(emptyCard)
            emptyCard.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            return
        }

        // 同名不同 ID 消歧（跨本页全部可见会话组计算唯一短标识）
        let titleEntries = renderedGroups.map { rg in
            (rg.group.key, rg.group.title, rg.group.fullSessionId, rg.group.shortFallbackId, rg.group.transportTag)
        }
        let disambiguatedTitles = disambiguateGroupTitles(titleEntries)

        for (gIdx, rg) in renderedGroups.enumerated() {
            let g = rg.group
            let key = g.key
            let countActive = g.allItems.filter(\.isActive).count
            let countAttention = g.allItems.filter { monitorRead.needsAttention(TaskMonitorGrouping.alert(for: $0)) }.count
            let hasActive = countActive > 0
            let hasAttention = countAttention > 0

            // 记忆用户的展开/收起；没有记录时默认只展开「未归档」视图里的第一个分组
            let defaultExpanded = (gIdx == 0 && !showArchivedTasks)
            // 离线展开渲染、关键词搜索或状态筛选时临时展开命中分组，不覆盖用户原记忆状态
            let forceOpen = renderForceExpandGroups || !query.isEmpty || filterActive
            let isCollapsed = forceOpen ? false : !(groupExpandState[groupStateKey(key)] ?? defaultExpanded)

            let groupBox = makeCard()
            if hasActive {
                groupBox.layer?.borderColor = accentCyan.withAlphaComponent(0.28).cgColor
            }

            let vStack = NSStackView()
            vStack.translatesAutoresizingMaskIntoConstraints = false
            vStack.orientation = .vertical
            vStack.alignment = .leading
            vStack.spacing = 6
            groupBox.addSubview(vStack)

            // 组头（整行可点击展开/收起，支持悬停与键盘操作，右侧按钮独立可点）
            let header = ClickableCardView()
            header.translatesAutoresizingMaskIntoConstraints = false
            header.identifier = NSUserInterfaceItemIdentifier("group-header:\(key)")
            header.onClick = { [weak self] in
                guard let self else { return }
                self.setGroupExpanded(key, isCollapsed)
                self.refreshTasksTab(tasks: self.recentTasksCache, force: true)
            }

            let chevron = makeLabel(isCollapsed ? "▸" : "▾", size: 12, weight: .bold, color: NSColor.white.withAlphaComponent(0.66))

            let displayGroupTitle = disambiguatedTitles[key] ?? g.title
            let gTitleLbl = makeLabel(displayGroupTitle, size: 13.2, weight: .semibold)
            let countText = L10n.groupHeaderSummary(
                total: g.allItems.count,
                active: countActive,
                attention: countAttention,
                isConversation: false,
                matched: (filterActive || !query.isEmpty) ? rg.matchedItems.count : nil
            )
            let latestTs = g.allItems.first?.updatedAt ?? 0
            let latestRel = L10n.relativeTime(latestTs)
            let latestLabel = latestRel.isEmpty ? nil : L10n.t("最近交互 \(latestRel)", "Last \(latestRel)")
            let gSubLbl = groupSubtitle(
                [countText, latestLabel, g.subtitle].compactMap { $0 }.joined(separator: "  ·  "),
                active: countActive, attention: countAttention
            )
            if !g.fullSessionId.isEmpty {
                header.toolTip = "\(g.agentForIcon):\(g.fullSessionId)"
            }

            header.addSubview(chevron)
            header.addSubview(gTitleLbl)
            header.addSubview(gSubLbl)

            let badge = AgentBadgeView()
            badge.translatesAutoresizingMaskIntoConstraints = false
            badge.appIcon = AgentIconResolver.icon(for: g.agentForIcon, appName: g.appForIcon)
            let meta = SynapseConfigStore.agents.first { $0.id == g.agentForIcon }
            badge.glyph = meta?.glyph ?? String(g.agentForIcon.prefix(2)).uppercased()
            badge.accent = hasActive ? accentCyan : (hasAttention ? accentAmber : accentGreen)
            header.addSubview(badge)

            let isCallerGroup = (groupMode == "caller")
            let repTask = g.allItems.first!
            let hasValidTargetJump = !(repTask.isProtocolCLI && repTask.targetSession.isEmpty)
            let showJump = isCallerGroup ? (repTask.callerAgent != "cli") : hasValidTargetJump
            let groupArchived = showArchivedTasks

            let archTag = groupArchiveActionMap.count + 1
            groupArchiveActionMap[archTag] = GroupArchiveActionInfo(
                groupKey: key,
                groupMode: groupMode,
                targetArchived: !groupArchived,
                scopeArchived: showArchivedTasks,
                isConversation: false,
                conversationId: nil
            )
            let aBtn = NSButton(
                title: groupArchived ? L10n.t("恢复", "Restore") : L10n.t("归档", "Archive"),
                target: self,
                action: #selector(handleToggleGroupArchive(_:))
            )
            aBtn.translatesAutoresizingMaskIntoConstraints = false
            aBtn.bezelStyle = .rounded
            aBtn.controlSize = .small
            aBtn.isEnabled = groupArchived || !hasActive
            aBtn.toolTip = (!groupArchived && hasActive)
                ? L10n.t("会话内仍有运行中的派单，结束后才能归档", "Session still has running dispatches")
                : nil
            aBtn.tag = archTag
            aBtn.identifier = NSUserInterfaceItemIdentifier("group-archive:\(key)")
            header.addSubview(aBtn)

            if showJump {
                let jumpTag = jumpTaskActionMap.count + 1
                jumpTaskActionMap[jumpTag] = (repTask, isCallerGroup)
                let jBtn = NSButton(
                    title: g.isExternalArchived ? L10n.t("已归档", "Archived") : L10n.t("切到会话", "Open Session"),
                    target: self,
                    action: isCallerGroup ? #selector(handleCallerSessionJumpButton(_:)) : #selector(handleTaskActionButton(_:))
                )
                jBtn.translatesAutoresizingMaskIntoConstraints = false
                jBtn.bezelStyle = .rounded
                jBtn.controlSize = .small
                jBtn.isEnabled = !g.isExternalArchived
                jBtn.toolTip = g.isExternalArchived
                    ? L10n.t("该会话已在宿主内归档，请先在宿主中取消归档", "Session is archived in host app")
                    : L10n.t("切到对应会话窗口（桌面端仅切到会话，不精确定位单条任务）", "Switch to session window (desktop apps open the session, not a specific task)")
                jBtn.tag = jumpTag
                jBtn.identifier = NSUserInterfaceItemIdentifier("group-jump:\(key)")
                header.addSubview(jBtn)
                NSLayoutConstraint.activate([
                    jBtn.trailingAnchor.constraint(equalTo: header.trailingAnchor, constant: -4),
                    jBtn.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                    aBtn.trailingAnchor.constraint(equalTo: jBtn.leadingAnchor, constant: -6),
                    aBtn.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                ])
            } else {
                NSLayoutConstraint.activate([
                    aBtn.trailingAnchor.constraint(equalTo: header.trailingAnchor, constant: -4),
                    aBtn.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                ])
            }

            NSLayoutConstraint.activate([
                header.heightAnchor.constraint(equalToConstant: 44),
                chevron.leadingAnchor.constraint(equalTo: header.leadingAnchor, constant: 4),
                chevron.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                chevron.widthAnchor.constraint(equalToConstant: 14),

                badge.leadingAnchor.constraint(equalTo: chevron.trailingAnchor, constant: 8),
                badge.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                badge.widthAnchor.constraint(equalToConstant: 24),
                badge.heightAnchor.constraint(equalToConstant: 24),

                gTitleLbl.topAnchor.constraint(equalTo: header.topAnchor, constant: 6),
                gTitleLbl.leadingAnchor.constraint(equalTo: badge.trailingAnchor, constant: 9),
                gTitleLbl.trailingAnchor.constraint(lessThanOrEqualTo: aBtn.leadingAnchor, constant: -10),

                gSubLbl.topAnchor.constraint(equalTo: gTitleLbl.bottomAnchor, constant: 2),
                gSubLbl.leadingAnchor.constraint(equalTo: gTitleLbl.leadingAnchor),
                gSubLbl.trailingAnchor.constraint(lessThanOrEqualTo: aBtn.leadingAnchor, constant: -10),
            ])

            vStack.addArrangedSubview(header)
            header.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

            if !isCollapsed {
                let hKey = historyStateKey(mode: groupMode, groupKey: key)
                let showRest = rg.isSubsetSearch && searchExpandedAllInGroup.contains(hKey)
                let sourceItems = showRest ? rg.allStatusItems : rg.matchedItems
                let visibleCount: Int
                if renderForceExpandHistory || filterActive {
                    visibleCount = sourceItems.count
                } else {
                    let cap = groupHistoryVisibleLimit[hKey] ?? Self.defaultVisibleItemsPerGroup
                    visibleCount = min(sourceItems.count, cap)
                }
                let slice = Array(sourceItems.prefix(visibleCount))
                for (rowOffset, itemTask) in slice.enumerated() {
                    let row = buildTaskRowCard(task: itemTask, index: rowOffset, compact: true, showActions: false)
                    vStack.addArrangedSubview(row)
                    row.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
                }

                let unmatchedRest = rg.isSubsetSearch ? max(0, rg.allStatusItems.count - rg.matchedItems.count) : 0
                if let footer = buildGroupHistoryFooter(
                    groupKey: key,
                    groupMode: groupMode,
                    shownCount: slice.count,
                    totalMatchCount: sourceItems.count,
                    unmatchedRestCount: unmatchedRest,
                    showingRestDuringSearch: showRest
                ) {
                    vStack.addArrangedSubview(footer)
                    footer.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
                }
            }

            NSLayoutConstraint.activate([
                vStack.topAnchor.constraint(equalTo: groupBox.topAnchor, constant: 8),
                vStack.bottomAnchor.constraint(equalTo: groupBox.bottomAnchor, constant: -8),
                vStack.leadingAnchor.constraint(equalTo: groupBox.leadingAnchor, constant: 10),
                vStack.trailingAnchor.constraint(equalTo: groupBox.trailingAnchor, constant: -10),
            ])

            stack.addArrangedSubview(groupBox)
            groupBox.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
    }

    // MARK: - 任务监控台只读详情展开与测试/渲染控制入口

    func toggleTaskDetail(task: DispatchTaskSummary, synchronousForRender: Bool = false) {
        let key = detailKey(forTask: task.task)
        if expandedDetailKey == key {
            expandedDetailKey = nil
            currentDetailLoadToken &+= 1
            refreshTasksTab(tasks: recentTasksCache, force: true)
            return
        }
        expandedDetailKey = key
        currentDetailLoadToken &+= 1
        let token = currentDetailLoadToken
        let tid = task.task
        let expectedConv = task.conversationId

        if synchronousForRender {
            let detail = DispatchTaskSummary.loadTaskDetailReadOnly(
                taskId: tid,
                requestToken: token,
                expectedConversationId: expectedConv
            )
            loadedDetailByKey[key] = detail
            refreshTasksTab(tasks: recentTasksCache, force: true)
            return
        }

        // 先清除同 key 的旧缓存，保证本次按需加载严格展示最新核验结果或加载态
        loadedDetailByKey.removeValue(forKey: key)
        refreshTasksTab(tasks: recentTasksCache, force: true)

        if let customLoader = detailLoaderOverrideForTesting {
            customLoader(key, token) { [weak self] detail in
                DispatchQueue.main.async {
                    self?.applyLoadedTaskDetail(detail, forKey: key, expectedTaskId: tid)
                }
            }
            return
        }

        detailLoadQueue.async { [weak self] in
            let detail = DispatchTaskSummary.loadTaskDetailReadOnly(
                taskId: tid,
                requestToken: token,
                expectedConversationId: expectedConv
            )
            DispatchQueue.main.async {
                self?.applyLoadedTaskDetail(detail, forKey: key, expectedTaskId: tid)
            }
        }
    }

    func toggleConversationMessageDetail(
        conversation: ConversationRecord,
        message: ConversationMessageRecord,
        synchronousForRender: Bool = false
    ) {
        let key = detailKey(forConversation: conversation.conversationId, messageId: message.messageId)
        if expandedDetailKey == key {
            expandedDetailKey = nil
            currentDetailLoadToken &+= 1
            refreshTasksTab(tasks: recentTasksCache, force: true)
            return
        }
        expandedDetailKey = key
        currentDetailLoadToken &+= 1
        let token = currentDetailLoadToken
        let expectedId = message.taskId ?? message.messageId

        if synchronousForRender {
            let detail = ConversationRecord.loadMessageDetailReadOnly(
                conversation: conversation,
                message: message,
                requestToken: token
            )
            loadedDetailByKey[key] = detail
            refreshTasksTab(tasks: recentTasksCache, force: true)
            return
        }

        loadedDetailByKey.removeValue(forKey: key)
        refreshTasksTab(tasks: recentTasksCache, force: true)

        if let customLoader = detailLoaderOverrideForTesting {
            customLoader(key, token) { [weak self] detail in
                DispatchQueue.main.async {
                    self?.applyLoadedTaskDetail(detail, forKey: key, expectedTaskId: expectedId)
                }
            }
            return
        }

        detailLoadQueue.async { [weak self] in
            let detail = ConversationRecord.loadMessageDetailReadOnly(
                conversation: conversation,
                message: message,
                requestToken: token
            )
            DispatchQueue.main.async {
                self?.applyLoadedTaskDetail(detail, forKey: key, expectedTaskId: expectedId)
            }
        }
    }

    func applyLoadedTaskDetail(_ detail: DispatchTaskDetail, forKey key: String, expectedTaskId: String) {
        guard detail.requestToken == currentDetailLoadToken,
              expandedDetailKey == key else {
            return
        }
        if !detail.isConversationMessageOnly && detail.resultVerification != .taskMismatch && detail.taskId != expectedTaskId {
            return
        }
        loadedDetailByKey[key] = detail
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    private func groupSubtitle(_ text: String, active: Int, attention: Int) -> NSTextField {
        let label = makeLabel(text, size: 10.8, color: readTint)
        // 只强调状态数字，避免早期的一条提醒把整组历史染黄。
        if active > 0 || attention > 0 {
            let value = NSMutableAttributedString(attributedString: label.attributedStringValue)
            let prefix = text.components(separatedBy: " · ").first ?? text
            value.addAttribute(.foregroundColor, value: active > 0 ? accentCyan : accentAmber,
                               range: NSRange(location: 0, length: prefix.utf16.count))
            label.attributedStringValue = value
        }
        return label
    }

    func setTaskDetailForRender(_ detail: DispatchTaskDetail?, forKey key: String?) {
        currentDetailLoadToken &+= 1
        expandedDetailKey = key
        if let key, let detail {
            loadedDetailByKey[key] = detail
        }
    }

    func setTaskStatusFilter(_ filter: TaskStatusFilter) {
        taskStatusFilter = filter
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    func expandGroupHistory(groupKey: String, mode: String? = nil) {
        let m = mode ?? effectiveTaskGroupMode()
        let hKey = historyStateKey(mode: m, groupKey: groupKey)
        let current = groupHistoryVisibleLimit[hKey] ?? Self.defaultVisibleItemsPerGroup
        groupHistoryVisibleLimit[hKey] = current + Self.historyExpandStep
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    func collapseGroupHistory(groupKey: String, mode: String? = nil) {
        let m = mode ?? effectiveTaskGroupMode()
        let hKey = historyStateKey(mode: m, groupKey: groupKey)
        groupHistoryVisibleLimit.removeValue(forKey: hKey)
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    private func refreshPermissionsTab(perms: PermissionReport) {
        axStatusLabel?.stringValue = perms.accessibility
            ? L10n.t("● 已授权", "● Granted")
            : L10n.t("● 未授权", "● Missing")
        axStatusLabel?.textColor = perms.accessibility ? accentGreen : accentAmber

        scStatusLabel?.stringValue = perms.screenRecording
            ? L10n.t("● 已授权", "● Granted")
            : L10n.t("● 未授权", "● Missing")
        scStatusLabel?.textColor = perms.screenRecording ? accentGreen : accentAmber

        let sockPath = GUISocketPaths.socketPath
        let displaySock = LocalEnvironmentDetector.shortenHomePath(sockPath)
        let sockOK = FileManager.default.fileExists(atPath: sockPath)
        let pid = ProcessInfo.processInfo.processIdentifier
        let recStates = recentTasksCache.filter { !$0.isSynapseArchived }
        let autoRecCount = recStates.filter { ["needs_watch_recovery", "waiting_target", "pending_delivery", "pending_finalize", "awaiting_receipt", "recheck_ready", "launch_retry_pending"].contains($0.recoveryState ?? "") }.count
        let manualRecCount = recStates.filter { ($0.recoveryState ?? "") == "manual_required" }.count
        let recTag = (autoRecCount > 0 || manualRecCount > 0)
            ? L10n.t(" · 恢复待处理 \(autoRecCount)/人工 \(manualRecCount)", " · Recovery pending \(autoRecCount)/manual \(manualRecCount)")
            : L10n.t(" · 自动恢复就绪", " · Auto-Recovery Ready")
        daemonStatusLabel?.stringValue = sockOK
            ? L10n.t("守护在线 · PID \(pid) · Socket: \(displaySock)\(recTag)", "Daemon Online · PID \(pid) · Socket: \(displaySock)\(recTag)")
            : L10n.t("守护未监听 · PID \(pid)\(recTag)", "Daemon Offline · PID \(pid)\(recTag)")
        daemonStatusLabel?.textColor = sockOK ? accentGreen : accentRed

        let now = Date().timeIntervalSince1970
        // 后台/监控台定时刷新绝不重置折叠态 hostBridgeExpanded、绝不清空桥接操作反馈，也绝不在执行中发起并发轮询
        if now - lastHostIntCheck > 15.0 && !isBatchBridging && inFlightBridgeHosts.isEmpty {
            refreshHostIntegrationStatus(force: false)
        }
    }

    private func synapseCLIPath() -> String? {
        SynapseConfigStore.resolveSynapseCLIPath()
    }

    // MARK: - R14 宿主桥接可折叠平铺网格与后台安全执行

    /// 供离线渲染与测试直接注入快照及展开态（同步递增序号，防止迟到的后台回读覆盖）
    func setHostBridgeSnapshotForRender(_ snapshot: HostBridgeSnapshot?, expanded: Bool? = nil) {
        hostBridgeRefreshSeq &+= 1
        lastHostIntCheck = Date().timeIntervalSince1970
        hostBridgeSnapshot = snapshot
        hostBridgeLoadFailed = (snapshot == nil)
        if let expanded {
            hostBridgeExpanded = expanded
        }
        applyHostBridgeDrawerMount(preserveScroll: false)
        applyHostBridgeSummaryAndGrid(preserveScroll: false)
    }

    func applyHostBridgeSnapshot(_ snapshot: HostBridgeSnapshot) {
        hostBridgeSnapshot = snapshot
        hostBridgeLoadFailed = false
        applyHostBridgeSummaryAndGrid(preserveScroll: true)
    }

    private func computeHostBridgeGridColumns() -> Int {
        let cardW: CGFloat
        if let card = hostBridgeCard, card.bounds.width > 120 {
            cardW = card.bounds.width
        } else {
            let winW = window?.contentView?.bounds.width ?? 920
            cardW = max(360, winW - 267)
        }
        return cardW >= 820 ? 4 : 2
    }

    private func savePermScrollOrigin() -> NSPoint? {
        permScrollView?.contentView.bounds.origin
    }

    private func restorePermScrollOrigin(_ origin: NSPoint?) {
        guard let sv = permScrollView, let origin else { return }
        permDocView?.layoutSubtreeIfNeeded()
        let docH = permDocView?.bounds.height ?? 0
        let visH = sv.contentView.bounds.height
        let maxY = max(0, docH - visH)
        let clampedY = min(max(0, origin.y), maxY)
        sv.contentView.scroll(to: NSPoint(x: 0, y: clampedY))
        sv.reflectScrolledClipView(sv.contentView)
    }

    private func toggleHostBridgeExpanded() {
        let saved = savePermScrollOrigin()
        hostBridgeExpanded.toggle()
        applyHostBridgeDrawerMount(preserveScroll: false)
        applyHostBridgeSummaryAndGrid(preserveScroll: false)
        restorePermScrollOrigin(saved)
        if hostBridgeExpanded && hostBridgeSnapshot == nil && !isRefreshingHostInt {
            refreshHostIntegrationStatus(force: true)
        }
    }

    private func applyHostBridgeDrawerMount(preserveScroll: Bool) {
        guard let card = hostBridgeCard, let header = hostBridgeHeaderRow, let drawer = hostBridgeDrawer else { return }
        let saved = preserveScroll ? savePermScrollOrigin() : nil
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        if hostBridgeExpanded {
            if drawer.superview !== card {
                hostBridgeHeaderBottomConstraint?.isActive = false
                card.addSubview(drawer)
                let cs = [
                    drawer.topAnchor.constraint(equalTo: header.bottomAnchor),
                    drawer.leadingAnchor.constraint(equalTo: card.leadingAnchor),
                    drawer.trailingAnchor.constraint(equalTo: card.trailingAnchor),
                    drawer.bottomAnchor.constraint(equalTo: card.bottomAnchor),
                ]
                hostBridgeDrawerConstraints = cs
                NSLayoutConstraint.activate(cs)
            }
        } else {
            if drawer.superview != nil {
                NSLayoutConstraint.deactivate(hostBridgeDrawerConstraints)
                hostBridgeDrawerConstraints = []
                drawer.removeFromSuperview()
                hostBridgeHeaderBottomConstraint?.isActive = true
            }
        }
        CATransaction.commit()
        if preserveScroll {
            restorePermScrollOrigin(saved)
        }
    }

    private func applyHostBridgeSummaryAndGrid(lang: AppLang? = nil, preserveScroll: Bool = true) {
        let activeLang = lang ?? L10n.current
        hostBridgeChevronLabel?.stringValue = hostBridgeExpanded ? "▾" : "▸"
        hostBridgeChevronLabel?.textColor = hostBridgeExpanded ? accentCyan : NSColor.white.withAlphaComponent(0.75)
        hostBridgeHeaderRow?.setAccessibilityLabel(
            L10n.t("3. 宿主一键桥接（仅 MCP），点击展开或收起", "3. Host Bridge (MCP Only), click to expand or collapse", lang: activeLang)
        )
        hostBridgeHeaderRow?.setAccessibilityValue(hostBridgeExpanded ? "expanded" : "collapsed")

        let hasAvailableHosts = (hostBridgeSnapshot?.availableCount ?? 0) > 0
        hostIntButton?.isEnabled = !isBatchBridging && inFlightBridgeHosts.isEmpty && hasAvailableHosts
        if let snap = hostBridgeSnapshot, snap.availableCount == 0 {
            hostIntButton?.toolTip = L10n.t(
                "未检测到本机已安装且支持的宿主，批量桥接已禁用",
                "No locally installed supported hosts detected; batch bridge disabled",
                lang: activeLang
            )
        } else {
            hostIntButton?.toolTip = L10n.t(
                "仅为本机已安装且启用中的支持宿主批量配置 Synapse MCP（改动后需重载或重启已打开宿主生效）",
                "Configure Synapse MCP for all locally installed enabled hosts (reload/restart running hosts to apply)",
                lang: activeLang
            )
        }

        if isBatchBridging {
            hostIntSubLabel?.stringValue = L10n.t("正在为本机已安装且启用中的宿主写入 Synapse MCP…", "Configuring Synapse MCP for locally installed enabled hosts…", lang: activeLang)
            hostIntSubLabel?.textColor = accentCyan
        } else if let snap = hostBridgeSnapshot {
            hostIntSubLabel?.stringValue = L10n.hostBridgeSummaryLine(snapshot: snap, lang: activeLang)
            let hasConflict = snap.ledgerCorrupted || snap.availableConflictCount > 0
            if hasConflict {
                hostIntSubLabel?.textColor = accentAmber
            } else if snap.availableCount == 0 {
                hostIntSubLabel?.textColor = NSColor.white.withAlphaComponent(0.58)
            } else if snap.availableBridgedCount > 0 && snap.availableBridgedCount >= snap.availableEnabledCount {
                hostIntSubLabel?.textColor = accentGreen
            } else {
                hostIntSubLabel?.textColor = NSColor.white.withAlphaComponent(0.74)
            }
        } else if hostBridgeLoadFailed {
            hostIntSubLabel?.stringValue = L10n.t("读取宿主 MCP 状态失败（展开可重试）", "Failed to read host MCP status (expand to retry)", lang: activeLang)
            hostIntSubLabel?.textColor = accentAmber
        } else {
            hostIntSubLabel?.stringValue = L10n.t("正在检测本机已安装宿主的 MCP 桥接状态…", "Checking MCP bridge status for installed hosts…", lang: activeLang)
            hostIntSubLabel?.textColor = NSColor.white.withAlphaComponent(0.62)
        }

        if let fb = hostBridgeFeedback {
            permHintLabel?.stringValue = L10n.t(fb.zh, fb.en, lang: activeLang)
            permHintLabel?.textColor = fb.isWarning ? accentAmber : accentGreen
        }

        if hostBridgeExpanded {
            rebuildHostBridgeGrid(lang: activeLang, preserveScroll: preserveScroll)
        }
    }

    private func makeBridgeTagPill(_ text: String, color: NSColor, identifier: String? = nil) -> NSView {
        let pill = NSView()
        pill.translatesAutoresizingMaskIntoConstraints = false
        pill.wantsLayer = true
        pill.layer?.cornerRadius = 4
        pill.layer?.backgroundColor = color.withAlphaComponent(0.14).cgColor
        pill.layer?.borderColor = color.withAlphaComponent(0.40).cgColor
        pill.layer?.borderWidth = 0.7
        if let identifier {
            pill.identifier = NSUserInterfaceItemIdentifier(identifier)
        }
        let lbl = makeLabel(text, size: 9.8, weight: .semibold, color: color)
        lbl.setContentCompressionResistancePriority(.required, for: .horizontal)
        lbl.setContentHuggingPriority(.required, for: .horizontal)
        pill.addSubview(lbl)
        NSLayoutConstraint.activate([
            lbl.topAnchor.constraint(equalTo: pill.topAnchor, constant: 2),
            lbl.bottomAnchor.constraint(equalTo: pill.bottomAnchor, constant: -2),
            lbl.leadingAnchor.constraint(equalTo: pill.leadingAnchor, constant: 5),
            lbl.trailingAnchor.constraint(equalTo: pill.trailingAnchor, constant: -5),
        ])
        return pill
    }

    private func bridgeStateAccent(_ host: HostBridgeItem) -> NSColor {
        switch host.bridgeState {
        case .connected, .connectedExternal: return host.canCancelManaged ? accentGreen : accentCyan
        case .conflict: return accentRed
        case .disconnected: return NSColor.white.withAlphaComponent(0.45)
        }
    }

    private func makeHostBridgeTile(host: HostBridgeItem, lang: AppLang) -> NSView {
        let tile = NSView()
        tile.translatesAutoresizingMaskIntoConstraints = false
        tile.wantsLayer = true
        tile.layer?.cornerRadius = 9
        tile.identifier = NSUserInterfaceItemIdentifier("host-bridge-tile:\(host.id)")

        let stateColor = bridgeStateAccent(host)
        let dimmed = !host.installed || host.disabled
        tile.layer?.backgroundColor = NSColor.white.withAlphaComponent(dimmed ? 0.028 : 0.045).cgColor
        let borderAlpha: CGFloat = host.bridgeState == .disconnected ? 0.11 : (host.bridgeState == .conflict ? 0.45 : 0.30)
        tile.layer?.borderColor = (host.bridgeState == .disconnected ? NSColor.white : stateColor).withAlphaComponent(borderAlpha).cgColor
        tile.layer?.borderWidth = 0.85

        // Row 1: 品牌图标 + 宿主名称 + 状态圆点
        let idRow = NSView()
        idRow.translatesAutoresizingMaskIntoConstraints = false

        let badge = AgentBadgeView()
        badge.translatesAutoresizingMaskIntoConstraints = false
        let meta = SynapseConfigStore.agents.first { $0.id == host.id }
        let appName = SynapseConfigStore.installedApps(for: host.id).first ?? meta?.defaultApp ?? host.title
        badge.appIcon = AgentIconResolver.icon(for: host.id, appName: appName)
        badge.glyph = meta?.glyph ?? String(host.title.prefix(2)).uppercased()
        badge.accent = stateColor
        badge.alphaValue = host.installed ? 1.0 : 0.58

        let nameLbl = makeLabel(
            host.title,
            size: 12.4,
            weight: .semibold,
            color: host.installed ? .white : NSColor.white.withAlphaComponent(0.66)
        )

        let dot = NSView()
        dot.translatesAutoresizingMaskIntoConstraints = false
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 3.5
        dot.layer?.backgroundColor = stateColor.cgColor

        for sub in [badge, nameLbl, dot] { idRow.addSubview(sub) }
        NSLayoutConstraint.activate([
            idRow.heightAnchor.constraint(equalToConstant: 20),
            badge.leadingAnchor.constraint(equalTo: idRow.leadingAnchor),
            badge.centerYAnchor.constraint(equalTo: idRow.centerYAnchor),
            badge.widthAnchor.constraint(equalToConstant: 20),
            badge.heightAnchor.constraint(equalToConstant: 20),
            nameLbl.leadingAnchor.constraint(equalTo: badge.trailingAnchor, constant: 7),
            nameLbl.centerYAnchor.constraint(equalTo: idRow.centerYAnchor),
            nameLbl.trailingAnchor.constraint(lessThanOrEqualTo: dot.leadingAnchor, constant: -6),
            dot.trailingAnchor.constraint(equalTo: idRow.trailingAnchor),
            dot.centerYAnchor.constraint(equalTo: idRow.centerYAnchor),
            dot.widthAnchor.constraint(equalToConstant: 7),
            dot.heightAnchor.constraint(equalToConstant: 7),
        ])

        // 仅描述配置情况，不由此推断宿主已加载。旧版配置的来源和命令仅在移除确认时展示。
        let stateText = L10n.hostBridgeStateLabel(item: host, lang: lang)
        let stateLbl = makeLabel(
            stateText,
            size: 11.0,
            weight: .medium,
            color: host.bridgeState == .disconnected ? NSColor.white.withAlphaComponent(0.58) : stateColor
        )
        stateLbl.identifier = NSUserInterfaceItemIdentifier("host-bridge-state:\(host.id)")
        let stateRow = NSStackView(views: [stateLbl])
        stateRow.translatesAutoresizingMaskIntoConstraints = false
        stateRow.orientation = .horizontal
        stateRow.alignment = .centerY
        stateRow.spacing = 6
        if host.disabled {
            stateRow.addArrangedSubview(makeBridgeTagPill(
                L10n.t("路由已禁用", "Route off", lang: lang),
                color: accentAmber,
                identifier: "host-bridge-tag-disabled:\(host.id)"
            ))
        }

        var tipLines = ["\(host.title) · \(stateText)"]
        if !host.mcpFile.isEmpty {
            tipLines.append(LocalEnvironmentDetector.shortenHomePath(host.mcpFile))
        }
        if !host.mcpSharedWith.isEmpty {
            let sharedSet = host.mcpSharedWith.sorted().joined(separator: ", ")
            tipLines.append(L10n.t("与 \(sharedSet) 共享配置，无法单独移除。", "Shared with \(sharedSet). Cannot be removed separately.", lang: lang))
        }
        if host.disabled {
            tipLines.append(L10n.t("路由已在「神经突触与路由」中禁用。", "Routing is off in Synapse & Routing.", lang: lang))
        }
        if host.mcpConfigured {
            tipLines.append(L10n.t("配置变更后，请重载 MCP 或重启 \(host.title)。", "After changes, reload MCP or restart \(host.title).", lang: lang))
        }
        tile.toolTip = tipLines.joined(separator: "\n")

        // 撤销权限始终以快照为准，点击后还需重新预览、确认。
        let actionRow = NSView()
        actionRow.translatesAutoresizingMaskIntoConstraints = false
        let busy = isBatchBridging || inFlightBridgeHosts.contains(host.id)

        func makeTileButton(
            title: String,
            identifier: String,
            enabled: Bool,
            bezel: NSColor? = nil,
            toolTip: String? = nil,
            actionKind: HostBridgeTileAction?
        ) -> NSButton {
            let btn = NSButton(title: title, target: self, action: #selector(handleHostBridgeTileButton(_:)))
            btn.translatesAutoresizingMaskIntoConstraints = false
            btn.bezelStyle = .rounded
            btn.controlSize = .small
            btn.identifier = NSUserInterfaceItemIdentifier(identifier)
            btn.isEnabled = enabled
            btn.toolTip = toolTip
            btn.setContentCompressionResistancePriority(.required, for: .horizontal)
            btn.setContentHuggingPriority(.required, for: .horizontal)
            if let bezel, enabled {
                btn.bezelColor = bezel
                btn.contentTintColor = .white
            }
            if let actionKind {
                let tag = hostBridgeActionMap.count + 1
                hostBridgeActionMap[tag] = (host.id, actionKind)
                btn.tag = tag
            }
            return btn
        }

        var rowButtons: [NSButton] = []
        switch host.bridgeState {
        case .disconnected:
            let canApply = !busy && host.installed && !host.disabled
            let tip: String = {
                if !host.installed {
                    return L10n.t("未检测到本机安装 \(host.title)，暂不写入配置", "\(host.title) is not installed on this Mac", lang: lang)
                }
                if host.disabled {
                    return L10n.t("\(host.title) 路由已禁用，请先在「神经突触与路由」页启用后再桥接", "Routing disabled for \(host.title); re-enable in Synapse & Routing before bridging", lang: lang)
                }
                return L10n.t("仅为 \(host.title) 写入 Synapse MCP 配置（不影响其他宿主；已打开宿主需重载/重启生效）", "Configure Synapse MCP for \(host.title) only (reload/restart running host to apply)", lang: lang)
            }()
            rowButtons.append(makeTileButton(
                title: busy ? L10n.t("处理中…", "Working…", lang: lang) : L10n.t("桥接", "Bridge", lang: lang),
                identifier: "host-bridge-apply:\(host.id)",
                enabled: canApply,
                bezel: modeControlBezel("app"),
                toolTip: tip,
                actionKind: .apply
            ))

        case .connected, .connectedExternal:
            if host.canCancelManaged {
                rowButtons.append(makeTileButton(
                    title: busy ? L10n.t("处理中…", "Working…", lang: lang) : L10n.t("取消桥接", "Disconnect", lang: lang),
                    identifier: "host-bridge-remove:\(host.id)",
                    enabled: !busy,
                    bezel: nil,
                    toolTip: L10n.t("查看将从 \(host.title) 移除的 MCP 配置，确认后再移除。", "Review the MCP entry in \(host.title) before confirming removal.", lang: lang),
                    actionKind: .remove
                ))
            } else {
                let reason: String
                if !host.mcpSharedWith.isEmpty {
                    reason = "shared_config"
                } else if host.mcpOwnership == "modified_by_user" {
                    reason = "modified_by_user"
                } else {
                    reason = host.bridgeState == .connected ? "no_managed_entries" : "external_unmanaged"
                }
                rowButtons.append(makeTileButton(
                    title: L10n.t("已保护，无法移除", "Removal blocked", lang: lang),
                    identifier: "host-bridge-protected:\(host.id)",
                    enabled: false,
                    bezel: nil,
                    toolTip: L10n.hostBridgeRefusedReasonLabel(reason, lang: lang),
                    actionKind: nil
                ))
            }

        case .conflict:
            rowButtons.append(makeTileButton(
                title: L10n.t("修复后可更改", "Repair required", lang: lang),
                identifier: "host-bridge-conflict:\(host.id)",
                enabled: false,
                bezel: nil,
                toolTip: L10n.hostBridgeRefusedReasonLabel(host.statusDetail, lang: lang),
                actionKind: nil
            ))
        }

        var prevBtn: NSButton? = nil
        for btn in rowButtons {
            actionRow.addSubview(btn)
            btn.centerYAnchor.constraint(equalTo: actionRow.centerYAnchor).isActive = true
            if let prev = prevBtn {
                btn.leadingAnchor.constraint(equalTo: prev.trailingAnchor, constant: 6).isActive = true
            } else {
                btn.leadingAnchor.constraint(equalTo: actionRow.leadingAnchor).isActive = true
            }
            prevBtn = btn
        }
        if let lastBtn = prevBtn {
            lastBtn.trailingAnchor.constraint(lessThanOrEqualTo: actionRow.trailingAnchor).isActive = true
        }

        for sub in [idRow, stateRow, actionRow] { tile.addSubview(sub) }
        NSLayoutConstraint.activate([
            idRow.topAnchor.constraint(equalTo: tile.topAnchor, constant: 8),
            idRow.leadingAnchor.constraint(equalTo: tile.leadingAnchor, constant: 10),
            idRow.trailingAnchor.constraint(equalTo: tile.trailingAnchor, constant: -10),

            stateRow.topAnchor.constraint(equalTo: idRow.bottomAnchor, constant: 4),
            stateRow.leadingAnchor.constraint(equalTo: tile.leadingAnchor, constant: 10),
            stateRow.trailingAnchor.constraint(lessThanOrEqualTo: tile.trailingAnchor, constant: -10),
            stateRow.heightAnchor.constraint(equalToConstant: 17),

            actionRow.topAnchor.constraint(equalTo: stateRow.bottomAnchor, constant: 6),
            actionRow.leadingAnchor.constraint(equalTo: tile.leadingAnchor, constant: 10),
            actionRow.trailingAnchor.constraint(equalTo: tile.trailingAnchor, constant: -10),
            actionRow.heightAnchor.constraint(equalToConstant: 22),
            actionRow.bottomAnchor.constraint(equalTo: tile.bottomAnchor, constant: -8),
        ])

        return tile
    }

    private func rebuildHostBridgeGrid(lang: AppLang? = nil, preserveScroll: Bool = true) {
        guard let container = hostBridgeGridContainer else { return }
        let activeLang = lang ?? L10n.current
        let saved = preserveScroll ? savePermScrollOrigin() : nil

        CATransaction.begin()
        CATransaction.setDisableActions(true)

        hostBridgeActionMap.removeAll(keepingCapacity: true)
        for sub in container.subviews {
            sub.removeFromSuperview()
        }
        hostBridgeFeedbackBanner = nil
        hostBridgeFeedbackLabel = nil

        var previousRow: NSView? = nil

        // 可选内联反馈条：仅在产生操作反馈后显示，且绝不被监控台定时刷新清空
        if let fb = hostBridgeFeedback {
            let banner = NSView()
            banner.translatesAutoresizingMaskIntoConstraints = false
            banner.wantsLayer = true
            banner.layer?.cornerRadius = 7
            let tint = fb.isWarning ? accentAmber : accentGreen
            banner.layer?.backgroundColor = tint.withAlphaComponent(0.11).cgColor
            banner.layer?.borderColor = tint.withAlphaComponent(0.32).cgColor
            banner.layer?.borderWidth = 0.75
            banner.identifier = NSUserInterfaceItemIdentifier("host-bridge-feedback-banner")

            let lbl = makeLabel(L10n.t(fb.zh, fb.en, lang: activeLang), size: 11.2, weight: .medium, color: tint)
            lbl.usesSingleLineMode = false
            lbl.maximumNumberOfLines = 3
            lbl.lineBreakMode = .byWordWrapping
            lbl.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            lbl.identifier = NSUserInterfaceItemIdentifier("host-bridge-feedback-label")
            banner.addSubview(lbl)
            NSLayoutConstraint.activate([
                lbl.topAnchor.constraint(equalTo: banner.topAnchor, constant: 6),
                lbl.bottomAnchor.constraint(equalTo: banner.bottomAnchor, constant: -6),
                lbl.leadingAnchor.constraint(equalTo: banner.leadingAnchor, constant: 9),
                lbl.trailingAnchor.constraint(equalTo: banner.trailingAnchor, constant: -9),
            ])
            container.addSubview(banner)
            NSLayoutConstraint.activate([
                banner.topAnchor.constraint(equalTo: container.topAnchor),
                banner.leadingAnchor.constraint(equalTo: container.leadingAnchor),
                banner.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            ])
            hostBridgeFeedbackBanner = banner
            hostBridgeFeedbackLabel = lbl
            previousRow = banner
        }

        guard let snap = hostBridgeSnapshot else {
            let emptyRow = NSView()
            emptyRow.translatesAutoresizingMaskIntoConstraints = false
            let msg = hostBridgeLoadFailed
                ? L10n.t("读取宿主桥接状态失败，请检查 synapse CLI 或点击重试。", "Failed to load host bridge status. Check synapse CLI or retry.", lang: activeLang)
                : L10n.t("正在读取本机已安装宿主真实接入状态…", "Reading real bridge status for locally installed hosts…", lang: activeLang)
            let msgLbl = makeLabel(msg, size: 11.4, color: hostBridgeLoadFailed ? accentAmber : NSColor.white.withAlphaComponent(0.65))
            msgLbl.usesSingleLineMode = false
            msgLbl.maximumNumberOfLines = 0
            msgLbl.lineBreakMode = .byWordWrapping
            msgLbl.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            emptyRow.addSubview(msgLbl)

            let retryBtn = NSButton(
                title: L10n.t("重试", "Retry", lang: activeLang),
                target: self,
                action: #selector(handleRetryHostBridgeStatus)
            )
            retryBtn.translatesAutoresizingMaskIntoConstraints = false
            retryBtn.bezelStyle = .rounded
            retryBtn.controlSize = .small
            retryBtn.isHidden = !hostBridgeLoadFailed
            retryBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
            retryBtn.setContentHuggingPriority(.required, for: .horizontal)
            emptyRow.addSubview(retryBtn)

            container.addSubview(emptyRow)
            NSLayoutConstraint.activate([
                emptyRow.heightAnchor.constraint(greaterThanOrEqualToConstant: 32),
                emptyRow.leadingAnchor.constraint(equalTo: container.leadingAnchor),
                emptyRow.trailingAnchor.constraint(equalTo: container.trailingAnchor),
                emptyRow.bottomAnchor.constraint(equalTo: container.bottomAnchor),
                msgLbl.leadingAnchor.constraint(equalTo: emptyRow.leadingAnchor, constant: 4),
                msgLbl.topAnchor.constraint(equalTo: emptyRow.topAnchor, constant: 4),
                msgLbl.bottomAnchor.constraint(equalTo: emptyRow.bottomAnchor, constant: -4),
                msgLbl.trailingAnchor.constraint(lessThanOrEqualTo: retryBtn.leadingAnchor, constant: -8),
                retryBtn.trailingAnchor.constraint(equalTo: emptyRow.trailingAnchor),
                retryBtn.centerYAnchor.constraint(equalTo: emptyRow.centerYAnchor),
            ])
            if let prev = previousRow {
                emptyRow.topAnchor.constraint(equalTo: prev.bottomAnchor, constant: 8).isActive = true
            } else {
                emptyRow.topAnchor.constraint(equalTo: container.topAnchor).isActive = true
            }
            CATransaction.commit()
            if preserveScroll {
                restorePermScrollOrigin(saved)
            }
            return
        }

        // 单一真源：仅平铺本机已安装且 Synapse 支持的宿主，保持入选者社区热度相对顺序；零宿主时展示清晰空态，绝不占位
        let ordered = snap.availableHosts
        if ordered.isEmpty {
            let zeroBox = NSView()
            zeroBox.translatesAutoresizingMaskIntoConstraints = false
            zeroBox.wantsLayer = true
            zeroBox.layer?.cornerRadius = 8
            zeroBox.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.03).cgColor
            zeroBox.layer?.borderColor = NSColor.white.withAlphaComponent(0.09).cgColor
            zeroBox.layer?.borderWidth = 0.75
            zeroBox.identifier = NSUserInterfaceItemIdentifier("host-bridge-empty-state")

            let msgLbl = makeLabel(
                L10n.hostBridgeEmptyStateMessage(lang: activeLang),
                size: 11.4,
                color: NSColor.white.withAlphaComponent(0.68)
            )
            msgLbl.usesSingleLineMode = false
            msgLbl.maximumNumberOfLines = 0
            msgLbl.lineBreakMode = .byWordWrapping
            msgLbl.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            msgLbl.identifier = NSUserInterfaceItemIdentifier("host-bridge-empty-label")
            zeroBox.addSubview(msgLbl)

            let refreshBtn = NSButton(
                title: L10n.t("刷新检测", "Refresh", lang: activeLang),
                target: self,
                action: #selector(handleRetryHostBridgeStatus)
            )
            refreshBtn.translatesAutoresizingMaskIntoConstraints = false
            refreshBtn.bezelStyle = .rounded
            refreshBtn.controlSize = .small
            refreshBtn.identifier = NSUserInterfaceItemIdentifier("host-bridge-empty-refresh")
            refreshBtn.setContentCompressionResistancePriority(.required, for: .horizontal)
            refreshBtn.setContentHuggingPriority(.required, for: .horizontal)
            zeroBox.addSubview(refreshBtn)

            container.addSubview(zeroBox)
            NSLayoutConstraint.activate([
                zeroBox.leadingAnchor.constraint(equalTo: container.leadingAnchor),
                zeroBox.trailingAnchor.constraint(equalTo: container.trailingAnchor),
                zeroBox.bottomAnchor.constraint(equalTo: container.bottomAnchor),
                msgLbl.topAnchor.constraint(equalTo: zeroBox.topAnchor, constant: 10),
                msgLbl.bottomAnchor.constraint(equalTo: zeroBox.bottomAnchor, constant: -10),
                msgLbl.leadingAnchor.constraint(equalTo: zeroBox.leadingAnchor, constant: 12),
                msgLbl.trailingAnchor.constraint(lessThanOrEqualTo: refreshBtn.leadingAnchor, constant: -10),
                refreshBtn.trailingAnchor.constraint(equalTo: zeroBox.trailingAnchor, constant: -10),
                refreshBtn.centerYAnchor.constraint(equalTo: zeroBox.centerYAnchor),
            ])
            if let prev = previousRow {
                zeroBox.topAnchor.constraint(equalTo: prev.bottomAnchor, constant: 8).isActive = true
            } else {
                zeroBox.topAnchor.constraint(equalTo: container.topAnchor).isActive = true
            }
            hostBridgeLastCols = 0
            CATransaction.commit()
            if preserveScroll {
                restorePermScrollOrigin(saved)
            }
            return
        }

        let cols = min(computeHostBridgeGridColumns(), max(1, ordered.count))
        hostBridgeLastCols = cols
        let colGap: CGFloat = 8
        let rowGap: CGFloat = 8

        var idx = 0
        while idx < ordered.count {
            let rowSlice = Array(ordered[idx..<min(idx + cols, ordered.count)])
            idx += cols

            let rowView = NSView()
            rowView.translatesAutoresizingMaskIntoConstraints = false
            container.addSubview(rowView)
            NSLayoutConstraint.activate([
                rowView.leadingAnchor.constraint(equalTo: container.leadingAnchor),
                rowView.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            ])
            if let prev = previousRow {
                rowView.topAnchor.constraint(equalTo: prev.bottomAnchor, constant: rowGap).isActive = true
            } else {
                rowView.topAnchor.constraint(equalTo: container.topAnchor).isActive = true
            }
            previousRow = rowView

            var rowItems: [NSView] = rowSlice.map { makeHostBridgeTile(host: $0, lang: activeLang) }
            while rowItems.count < cols {
                let spacer = NSView()
                spacer.translatesAutoresizingMaskIntoConstraints = false
                rowItems.append(spacer)
            }

            let firstItem = rowItems[0]
            for (cIdx, itemView) in rowItems.enumerated() {
                rowView.addSubview(itemView)
                NSLayoutConstraint.activate([
                    itemView.topAnchor.constraint(equalTo: rowView.topAnchor),
                    itemView.bottomAnchor.constraint(equalTo: rowView.bottomAnchor),
                ])
                if cIdx == 0 {
                    itemView.leadingAnchor.constraint(equalTo: rowView.leadingAnchor).isActive = true
                } else {
                    itemView.leadingAnchor.constraint(equalTo: rowItems[cIdx - 1].trailingAnchor, constant: colGap).isActive = true
                    itemView.widthAnchor.constraint(equalTo: firstItem.widthAnchor).isActive = true
                }
                if cIdx == rowItems.count - 1 {
                    itemView.trailingAnchor.constraint(equalTo: rowView.trailingAnchor).isActive = true
                }
            }
        }

        if let last = previousRow {
            last.bottomAnchor.constraint(equalTo: container.bottomAnchor).isActive = true
        }

        CATransaction.commit()
        if preserveScroll {
            restorePermScrollOrigin(saved)
        }
    }

    @objc private func handleRetryHostBridgeStatus() {
        refreshHostIntegrationStatus(force: true)
    }

    @objc private func handleHostBridgeTileButton(_ sender: NSButton) {
        guard let info = hostBridgeActionMap[sender.tag] else { return }
        switch info.kind {
        case .apply:
            applySingleHostBridge(hostId: info.hostId)
        case .remove:
            requestRemoveHostBridge(hostId: info.hostId)
        }
    }

    private func setHostBridgeFeedback(zh: String, en: String, isWarning: Bool) {
        hostBridgeFeedback = (zh: zh, en: en, isWarning: isWarning)
        permHintLabel?.stringValue = L10n.t(zh, en)
        permHintLabel?.textColor = isWarning ? accentAmber : accentGreen
    }

    private func finishBridgeMutationResult(_ res: HostBridgeActionResult, opSeq: UInt64, hostId: String?, isBatch: Bool) {
        if isBatch {
            isBatchBridging = false
        } else if let hostId {
            inFlightBridgeHosts.remove(hostId)
        }
        lastHostIntCheck = Date().timeIntervalSince1970

        var msgZh = res.messageZh.trimmingCharacters(in: .whitespacesAndNewlines)
        var msgEn = res.messageEn.trimmingCharacters(in: .whitespacesAndNewlines)
        if msgZh.isEmpty {
            msgZh = res.ok
                ? "操作已完成。"
                : "操作未完成：\(L10n.hostBridgeRefusedReasonLabel(res.refusedReason ?? "unknown", lang: .zh))"
        }
        if msgEn.isEmpty {
            msgEn = res.ok
                ? "Operation completed."
                : "Operation failed: \(L10n.hostBridgeRefusedReasonLabel(res.refusedReason ?? "unknown", lang: .en))"
        }
        if res.ok && res.changed && res.reloadRequired {
            if !msgZh.contains("重载") && !msgZh.contains("重启") {
                msgZh += "（已打开的宿主需重载/重启后生效）"
            }
            if !msgEn.lowercased().contains("reload") && !msgEn.lowercased().contains("restart") {
                msgEn += " (Reload/restart running host to activate.)"
            }
        }
        setHostBridgeFeedback(zh: msgZh, en: msgEn, isWarning: !res.ok)

        if let snap = res.refreshedSnapshot {
            if opSeq == hostBridgeRefreshSeq {
                hostBridgeSnapshot = snap
                hostBridgeLoadFailed = false
            } else if inFlightBridgeHosts.isEmpty && !isBatchBridging {
                hostBridgeSnapshot = snap
                hostBridgeLoadFailed = false
                refreshHostIntegrationStatus(force: true)
            }
        } else if inFlightBridgeHosts.isEmpty && !isBatchBridging {
            refreshHostIntegrationStatus(force: true)
        }

        applyHostBridgeSummaryAndGrid(preserveScroll: true)
    }

    func applySingleHostBridge(hostId: String) {
        guard !isBatchBridging, !inFlightBridgeHosts.contains(hostId) else { return }
        inFlightBridgeHosts.insert(hostId)
        hostBridgeRefreshSeq &+= 1
        let opSeq = hostBridgeRefreshSeq
        applyHostBridgeSummaryAndGrid(preserveScroll: true)

        let runner = bridgeActionRunnerForTesting
        hostBridgeQueue.async { [weak self] in
            let res = runner?("apply", hostId, nil) ?? SynapseConfigStore.applyHostBridge(hostId: hostId)
            DispatchQueue.main.async {
                self?.finishBridgeMutationResult(res, opSeq: opSeq, hostId: hostId, isBatch: false)
            }
        }
    }

    func buildHostBridgeRemovalAlert(preview: HostBridgeRemovePreview, lang: AppLang? = nil) -> (alert: NSAlert, isLegacyConfirm: Bool) {
        let activeLang = lang ?? L10n.current
        let isLegacyConfirm = (preview.mcpAction == "needs_legacy_confirm") && (preview.legacyConfirmToken != nil)
        let alert = NSAlert()
        alert.alertStyle = .warning

        let effectivePaths = preview.willRemovePaths.isEmpty && !preview.mcpFile.isEmpty
            ? [preview.mcpFile]
            : preview.willRemovePaths
        let shortPaths = effectivePaths.map { LocalEnvironmentDetector.shortenHomePath($0) }
        let pathsBlockZh = shortPaths.isEmpty
            ? "  - \(preview.title) 的 MCP 配置文件"
            : shortPaths.map { "  - \($0)" }.joined(separator: "\n")
        let pathsBlockEn = shortPaths.isEmpty
            ? "  - \(preview.title) MCP config file"
            : shortPaths.map { "  - \($0)" }.joined(separator: "\n")

        func buildPreserveText(_ l: AppLang) -> String {
            var ordered: [String] = []
            var seen = Set<String>()
            let defaults = [
                L10n.t("用户自定义配置与外部 MCP 项", "User custom configs & external MCP entries", lang: l),
                L10n.t("登录态与会话历史", "Login state & session history", lang: l),
                L10n.t("路由设置", "Routing settings", lang: l),
                L10n.t("其他宿主配置", "Other host configs", lang: l),
            ]
            for raw in preview.willPreserveItems {
                if let loc = L10n.hostBridgeLocalizePreserveItem(raw, lang: l), !seen.contains(loc) {
                    ordered.append(loc)
                    seen.insert(loc)
                }
            }
            for def in defaults where !seen.contains(def) {
                ordered.append(def)
                seen.insert(def)
            }
            return ordered.joined(separator: l == .zh ? "、" : ", ")
        }
        let preserveZh = buildPreserveText(.zh)
        let preserveEn = buildPreserveText(.en)

        var bodyZhParts: [String] = []
        var bodyEnParts: [String] = []

        alert.messageText = L10n.t(
            "确认取消 \(preview.title) 的 MCP 桥接？",
            "Disconnect \(preview.title) Synapse MCP?",
            lang: activeLang
        )
        if isLegacyConfirm {
            bodyZhParts.append("这项配置符合旧版 Synapse 的格式，未找到对应的安装记录。请核对下列信息后再确认。")
            bodyEnParts.append("This entry matches an older Synapse format. No matching installation record was found. Check the details before confirming.")
        }
        bodyZhParts.append("• 仅移除以下文件中的 agent-synapse MCP 条目\n\(pathsBlockZh)")
        bodyEnParts.append("• Only the agent-synapse MCP entry will be removed from\n\(pathsBlockEn)")
        if isLegacyConfirm {
            if let cmd = preview.legacyCommandSummary, !cmd.isEmpty {
                bodyZhParts.append("• 启动命令  \(cmd)")
                bodyEnParts.append("• Launch command  \(cmd)")
            }
            if !preview.legacyEnvKeys.isEmpty {
                let keysStr = preview.legacyEnvKeys.joined(separator: ", ")
                bodyZhParts.append("• 环境变量名  \(keysStr)")
                bodyEnParts.append("• Environment variable names  \(keysStr)")
            }
        }
        bodyZhParts.append("• 保留配置文件以及\(preserveZh)。")
        bodyEnParts.append("• The config file and these settings will be kept\n  \(preserveEn)")
        if preview.reloadRequired {
            bodyZhParts.append("• 如果 \(preview.title) 正在运行，请手动重载 MCP 或重启 \(preview.title) 使更改生效。")
            bodyEnParts.append("• If \(preview.title) is running, reload MCP or restart \(preview.title) to apply the change.")
        } else {
            bodyZhParts.append("• 无需重启宿主。")
            bodyEnParts.append("• No restart is needed.")
        }

        alert.informativeText = L10n.t(bodyZhParts.joined(separator: "\n"), bodyEnParts.joined(separator: "\n"), lang: activeLang)

        if isLegacyConfirm {
            // 历史旧 MCP 二次确认默认按钮必须为「取消」（绑定回车 \r），防误删
            let cancelBtn = alert.addButton(withTitle: L10n.t("取消（保留配置）", "Cancel (Keep Config)", lang: activeLang))
            cancelBtn.keyEquivalent = "\r"
            let confirmBtn = alert.addButton(withTitle: L10n.t("确认取消桥接", "Confirm Disconnect", lang: activeLang))
            confirmBtn.keyEquivalent = ""
            if #available(macOS 11.0, *) {
                confirmBtn.hasDestructiveAction = true
            }
        } else {
            let confirmBtn = alert.addButton(withTitle: L10n.t("确认取消桥接", "Disconnect", lang: activeLang))
            if #available(macOS 11.0, *) {
                confirmBtn.hasDestructiveAction = true
            }
            _ = alert.addButton(withTitle: L10n.t("取消", "Cancel", lang: activeLang))
        }

        return (alert, isLegacyConfirm)
    }

    func requestRemoveHostBridge(hostId: String) {
        guard !isBatchBridging, !inFlightBridgeHosts.contains(hostId) else { return }
        inFlightBridgeHosts.insert(hostId)
        hostBridgeRefreshSeq &+= 1
        applyHostBridgeSummaryAndGrid(preserveScroll: true)

        let previewLoader = bridgePreviewLoaderForTesting
        let hostTitleFallback = hostBridgeSnapshot?.host(id: hostId)?.title
            ?? SynapseConfigStore.agents.first(where: { $0.id == hostId })?.title
            ?? hostId

        hostBridgeQueue.async { [weak self] in
            let preview = previewLoader?(hostId) ?? SynapseConfigStore.previewHostBridgeRemoval(hostId: hostId)
            DispatchQueue.main.async {
                guard let self else { return }
                guard let p = preview, p.ok else {
                    self.inFlightBridgeHosts.remove(hostId)
                    self.setHostBridgeFeedback(
                        zh: "⚠ 无法读取 \(hostTitleFallback) 的取消桥接影响预览，未改动任何宿主配置。",
                        en: "⚠ Could not preview disconnect impact for \(hostTitleFallback); no files were changed.",
                        isWarning: true
                    )
                    self.applyHostBridgeSummaryAndGrid(preserveScroll: true)
                    self.refreshHostIntegrationStatus(force: true)
                    return
                }

                guard p.canProceed else {
                    self.inFlightBridgeHosts.remove(hostId)
                    let reasonsZh = p.refusedReasons.isEmpty
                        ? L10n.hostBridgeRefusedReasonLabel("no_managed_entries", lang: .zh)
                        : p.refusedReasons.map { L10n.hostBridgeRefusedReasonLabel($0, lang: .zh) }.joined(separator: "；")
                    let reasonsEn = p.refusedReasons.isEmpty
                        ? L10n.hostBridgeRefusedReasonLabel("no_managed_entries", lang: .en)
                        : p.refusedReasons.map { L10n.hostBridgeRefusedReasonLabel($0, lang: .en) }.joined(separator: "; ")
                    self.setHostBridgeFeedback(
                        zh: "⚠ 无法取消 \(p.title) 桥接：\(reasonsZh)（原配置已保护保留）",
                        en: "⚠ Cannot disconnect \(p.title): \(reasonsEn) (original config preserved)",
                        isWarning: true
                    )
                    self.applyHostBridgeSummaryAndGrid(preserveScroll: true)
                    return
                }

                let (alert, isLegacyConfirm) = self.buildHostBridgeRemovalAlert(preview: p)
                let confirmed: Bool
                if let hook = self.bridgeConfirmHandlerForTesting {
                    confirmed = hook(p, alert)
                } else {
                    let resp = alert.runModal()
                    confirmed = isLegacyConfirm ? (resp == .alertSecondButtonReturn) : (resp == .alertFirstButtonReturn)
                }

                guard confirmed else {
                    self.inFlightBridgeHosts.remove(hostId)
                    self.setHostBridgeFeedback(
                        zh: "已取消撤销 \(p.title) 桥接（未改动任何宿主配置）",
                        en: "Cancelled disconnecting \(p.title) (no host files changed)",
                        isWarning: false
                    )
                    self.applyHostBridgeSummaryAndGrid(preserveScroll: true)
                    return
                }

                self.hostBridgeRefreshSeq &+= 1
                let opSeq = self.hostBridgeRefreshSeq
                let token = isLegacyConfirm ? p.legacyConfirmToken : nil
                let runner = self.bridgeActionRunnerForTesting
                self.hostBridgeQueue.async { [weak self] in
                    let res = runner?("remove", hostId, token)
                        ?? SynapseConfigStore.removeHostBridge(hostId: hostId, confirmLegacyToken: token)
                    DispatchQueue.main.async {
                        self?.finishBridgeMutationResult(res, opSeq: opSeq, hostId: hostId, isBatch: false)
                    }
                }
            }
        }
    }

    func refreshHostIntegrationStatus(force: Bool) {
        if (isRefreshingHostInt && !force) || isBatchBridging || !inFlightBridgeHosts.isEmpty {
            return
        }
        isRefreshingHostInt = true
        lastHostIntCheck = Date().timeIntervalSince1970
        hostBridgeRefreshSeq &+= 1
        let seq = hostBridgeRefreshSeq
        let loader = bridgeSnapshotLoaderForTesting
        hostBridgeQueue.async { [weak self] in
            let snap = loader?() ?? SynapseConfigStore.loadHostBridgeSnapshot()
            DispatchQueue.main.async {
                guard let self else { return }
                self.isRefreshingHostInt = false
                // 严格按递增序号拦截慢回读，绝不用过期结果覆盖更新的桥接快照
                guard seq == self.hostBridgeRefreshSeq else { return }
                if let snap {
                    self.hostBridgeSnapshot = snap
                    self.hostBridgeLoadFailed = false
                } else {
                    self.hostBridgeLoadFailed = true
                }
                self.applyHostBridgeSummaryAndGrid(preserveScroll: true)
            }
        }
    }

    @objc private func handleIntegrateHosts() {
        guard !isBatchBridging, inFlightBridgeHosts.isEmpty, (hostBridgeSnapshot?.availableCount ?? 0) > 0 else { return }
        isBatchBridging = true
        hostBridgeRefreshSeq &+= 1
        let opSeq = hostBridgeRefreshSeq
        applyHostBridgeSummaryAndGrid(preserveScroll: true)

        let runner = bridgeActionRunnerForTesting
        hostBridgeQueue.async { [weak self] in
            let res = runner?("apply_all", nil, nil) ?? SynapseConfigStore.applyAllHostBridges()
            DispatchQueue.main.async {
                self?.finishBridgeMutationResult(res, opSeq: opSeq, hostId: nil, isBatch: true)
            }
        }
    }

    // MARK: - 交互事件

    private func selectTab(_ tab: ConsoleTab) {
        // 各页内容的约束最小尺寸不同，切页时 AppKit 会把窗口撑大/缩小；切换前后锁定窗口 frame
        let lockedFrame: NSRect? = {
            guard let win = window, !win.styleMask.contains(.fullScreen) else { return nil }
            return win.frame
        }()
        defer {
            if let win = window, let f = lockedFrame, win.frame != f {
                win.setFrame(f, display: true, animate: false)
            }
        }
        currentTab = tab
        for (t, btn) in navButtons {
            btn.isSelected = (t == tab)
        }
        for (idx, view) in tabViews.enumerated() {
            view.isHidden = (idx != tab.rawValue)
        }
        updatePageTitle()
        if tab == .permissions && hostBridgeSnapshot == nil && !isRefreshingHostInt && !disableExpandPersistence {
            refreshHostIntegrationStatus(force: false)
        }
    }

    @objc private func handleLanguagePopupChanged(_ sender: NSPopUpButton) {
        let codes = ["auto", "zh", "en"]
        let idx = sender.indexOfSelectedItem
        guard idx >= 0 && idx < codes.count else { return }
        SynapseConfigStore.setLanguage(codes[idx])
        lastTransientHint = nil
        if let fb = hostBridgeFeedback {
            permHintLabel?.stringValue = L10n.t(fb.zh, fb.en)
            permHintLabel?.textColor = fb.isWarning ? accentAmber : accentGreen
        } else {
            permHintLabel?.stringValue = ""
        }
        applyLocalization()
        refreshRoutingTab()
        refreshTasksTab(tasks: recentTasksCache, force: true)
        onLanguageChanged?()
    }

    @objc private func handleTogglePin() {
        isPinnedOnTop.toggle()
        window?.level = isPinnedOnTop ? .floating : .normal
        pinButton?.state = isPinnedOnTop ? .on : .off
        applyLocalization()
    }

    @objc private func handleHideToMenuBar() {
        hideToMenuBar()
    }

    @objc private func handlePresetChanged(_ sender: NSSegmentedControl) {
        ensureDraftLoaded()
        let mode: String
        switch sender.selectedSegment {
        case 0: mode = "auto"
        case 1: mode = "app"
        case 2: mode = "notify"
        default: return
        }
        for a in SynapseConfigStore.installedAgents {
            let avail = SynapseConfigStore.availableModes(for: a.id)
            if mode == "auto" {
                draftModes[a.id] = avail.contains(a.defaultMode) ? a.defaultMode : (avail.first ?? "notify")
            } else if avail.contains(mode) {
                draftModes[a.id] = mode
            } else {
                draftModes[a.id] = avail.first ?? "notify"
            }
        }
        recomputeDraftDirty()
        lastTransientHint = nil
        synapseCanvas?.triggerBurst(agentId: nil)
        refreshRoutingTab()
    }

    @objc private func handleSelectedAgentModeChanged(_ sender: NSSegmentedControl) {
        ensureDraftLoaded()
        guard let meta = SynapseConfigStore.installedAgents.first(where: { $0.id == selectedAgentId }) else { return }
        guard sender.selectedSegment >= 0 && sender.selectedSegment < currentInspectorModes.count else { return }
        let chosen = currentInspectorModes[sender.selectedSegment]
        draftModes[meta.id] = chosen
        recomputeDraftDirty()
        lastTransientHint = nil
        synapseCanvas?.triggerBurst(agentId: meta.id)
        refreshRoutingTab()
    }

    @objc private func handleSelectedAgentAppChanged(_ sender: NSPopUpButton) {
        ensureDraftLoaded()
        guard let meta = SynapseConfigStore.installedAgents.first(where: { $0.id == selectedAgentId }) else { return }
        let rawValue = (sender.selectedItem?.representedObject as? String)
            ?? sender.titleOfSelectedItem?.trimmingCharacters(in: .whitespacesAndNewlines)
            ?? ""
        guard !rawValue.isEmpty else { return }
        if draftMode(for: meta.id) == "tui" {
            draftTerminals[meta.id] = rawValue
        } else {
            draftApps[meta.id] = rawValue
        }
        recomputeDraftDirty()
        lastTransientHint = nil
        synapseCanvas?.triggerBurst(agentId: meta.id)
        refreshRoutingTab()
    }

    @objc private func handleSelectedAgentACPChanged(_ sender: NSTextField) {
        ensureDraftLoaded()
        guard let meta = SynapseConfigStore.installedAgents.first(where: { $0.id == selectedAgentId }) else { return }
        draftACPCommands[meta.id] = sender.stringValue
        recomputeDraftDirty()
        lastTransientHint = nil
        refreshRoutingTab()
    }

    @objc private func handleCopyMCPSnippet() {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(SynapseConfigStore.mcpConfigSnippet(), forType: .string)
        flashConfigSaved(L10n.t("已复制 MCP 配置 JSON 到剪贴板", "Copied MCP JSON to clipboard"))
    }

    @objc private func handleIdleStepperChanged() {
        ensureDraftLoaded()
        draftMinIdle = round((minIdleStepper?.doubleValue ?? 2.0) * 10) / 10
        recomputeDraftDirty()
        lastTransientHint = nil
        refreshRoutingTab()
    }

    // 授权和撤销都由用户点按触发。仅查看状态、切换 Agent 或刷新页面不会改写授权。
    private enum DeliveryAction: Equatable {
        case status
        case enable(previousID: String?)
        case revoke(id: String, session: String)

        var arguments: [String] {
            switch self {
            case .status: return ["status"]
            case .enable(let id):
                return ["enable", "--all-sessions", "--as-user"] + (id.map { ["--if-id", $0] } ?? [])
            case .revoke(let id, _): return ["unregister", "--if-id", id]
            }
        }

        var title: String {
            switch self {
            case .status: return L10n.t("刷新状态", "Refresh Status")
            case .enable: return L10n.t("开启后台投递", "Enable Background Delivery")
            case .revoke: return L10n.t("撤销登记…", "Revoke…")
            }
        }
    }

    private func updateDeliveryButton() {
        switch pendingDelivery {
        case .enable: sidecarButton?.title = L10n.t("开启中…", "Enabling…")
        case .revoke: sidecarButton?.title = L10n.t("撤销中…", "Revoking…")
        case .status: sidecarButton?.title = L10n.t("检查中…", "Checking…")
        case nil: sidecarButton?.title = L10n.t("后台投递…", "Background…")
        }
        sidecarButton?.isEnabled = pendingDelivery == nil && !isDraftDirty
    }

    @objc private func handleAppDelivery() {
        manageAppDelivery(.status)
    }

    private func manageAppDelivery(_ operation: DeliveryAction) {
        guard pendingDelivery == nil, sidecarButton?.isHidden == false, currentTab == .routing,
              selectedAgentId == "agy", !isDraftDirty else { return }
        pendingDelivery = operation
        updateDeliveryButton()
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let result = SynapseConfigStore.runSynapseCLI(["config", "agy-sidecar"] + operation.arguments)
            let state = result.exitCode == 0 ? (result.json ?? [:]) : [:]
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.pendingDelivery = nil
                self.updateDeliveryButton()
                guard let win = self.window, win.isVisible, win.attachedSheet == nil,
                      self.currentTab == .routing, self.selectedAgentId == "agy",
                      self.sidecarButton?.isHidden == false, !self.isDraftDirty else { return }
                self.presentAppDelivery(state, on: win)
            }
        }
    }

    private static func deliveryAlert(session: String = "") -> NSAlert {
        let alert = NSAlert()
        if !session.isEmpty {
            // 旧版会话需要核对完整 ID，使用单行等宽文本，避免系统弹窗在 UUID 中间折行。
            let label = NSTextField(labelWithString: session)
            label.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
            label.isSelectable = true
            label.setAccessibilityLabel(L10n.t("会话 ID", "Conversation ID"))
            label.sizeToFit()
            alert.accessoryView = label
        }
        return alert
    }

    private struct DeliveryDialog {
        let alert: NSAlert
        let actions: [DeliveryAction]

        init(_ title: String, _ detail: String, session: String = "", actions: [DeliveryAction] = []) {
            alert = deliveryAlert(session: session)
            self.actions = actions
            alert.messageText = title
            alert.informativeText = detail
            let dismiss: String
            if case .enable = actions.first {
                dismiss = L10n.t("取消", "Cancel")
            } else {
                dismiss = L10n.t("关闭", "Close")
            }
            alert.addButton(withTitle: dismiss).keyEquivalent = "\r"
            for action in actions {
                alert.addButton(withTitle: action.title).keyEquivalent = ""
            }
        }

        // 第一个按钮始终是取消或关闭，系统取消和未知响应也不能触发操作。
        func action(for response: NSApplication.ModalResponse) -> DeliveryAction? {
            let index = response.rawValue - NSApplication.ModalResponse.alertSecondButtonReturn.rawValue
            return actions.indices.contains(index) ? actions[index] : nil
        }
    }

    private static func deliveryDialog(_ state: [String: Any]) -> DeliveryDialog {
        let reason = state["reason"] as? String ?? ""
        let valid = state["ok"] as? Bool == true
        let selected = state["selected"] as? Bool
        let route = state["appRoute"] as? Bool == true
        let enabled = state["enabled"] as? Bool
        let ready = state["ready"] as? Bool
        let name = state["sidecarId"] as? String ?? ""
        let session = state["sessionId"] as? String
        let all = state["scope"] as? String == "all" && session == ""
        let title = L10n.t("Antigravity 后台投递", "Antigravity background delivery")

        if valid && reason == "unregistered" && selected == false {
            return DeliveryDialog(title, L10n.t("已撤销登记。新请求将遵循原有 App 路由。", "Registration removed. New requests follow the regular App route."))
        }
        if valid && reason == "revoked_manifest_preserved" {
            return DeliveryDialog(title, L10n.t("已撤销本地授权。宿主清单有变动，已保留。请在 Antigravity 中检查，投递仍暂停。", "Access revoked locally. Check the modified manifest in Antigravity. Delivery remains paused."))
        }
        if valid && reason == "revoked_host_config_preserved" {
            return DeliveryDialog(title, L10n.t("已撤销本地授权。保留了宿主配置，请在 Antigravity 中检查 Agent Synapse。", "Access revoked locally. Host settings were preserved. Check Agent Synapse in Antigravity."))
        }
        if reason == "registration_changed" {
            return DeliveryDialog(title, L10n.t("登记已变更。请重新打开「后台投递」核对状态。", "Registration changed. Reopen Background to check the current status."))
        }

        // 旧版单会话不能原地扩大范围。恢复同一份全量登记时，再用 ID 防止并发替换。
        let first = reason == "not_registered" && selected == false && name.isEmpty && session == "" && state["scope"] == nil
        let resume = reason == "host_disabled" && selected == true && all && !name.isEmpty
        let allScope = L10n.t(
            "授权覆盖当前和今后可核验的主会话。每条消息只发给指定目标。",
            "This covers all current and future main conversations that can be verified. Each message goes only to its specified target."
        )
        if valid && route && enabled == false && ready == false && (first || resume) {
            let prompt = resume
                ? L10n.t("重新开启 Antigravity 后台投递？", "Re-enable Antigravity background delivery?")
                : L10n.t("开启 Antigravity 后台投递？", "Enable Antigravity background delivery?")
            let consent = allScope + "\n\n" + L10n.t(
                "以你的身份发送，可能消耗额度。仅启用 Agent Synapse 后台投递，开启时不会发消息。",
                "Agent Synapse sends as you and may use your quota. This enables only background delivery and sends no messages now."
            )
            var actions: [DeliveryAction] = [.enable(previousID: resume ? name : nil)]
            if resume { actions.append(.revoke(id: name, session: "")) }
            return DeliveryDialog(prompt, consent, actions: actions)
        }

        guard selected == true, !name.isEmpty, let sid = session,
              all || (state["scope"] == nil && UUID(uuidString: sid) != nil && sid != "00000000-0000-0000-0000-000000000000") else {
            return DeliveryDialog(title, L10n.t("无法确认登记状态。请检查已保存的 App 路由和 Antigravity 配置后重试。", "Cannot confirm registration. Check the saved App route and Antigravity settings, then try again."))
        }

        let revoke = DeliveryAction.revoke(id: name, session: sid)
        let scope = all ? allScope : L10n.t(
            "旧版授权仅限下方会话。要用于其他主会话，请先撤销登记，再重新开启。",
            "Legacy access covers only this conversation. To include other main conversations, revoke it first, then enable again."
        )
        if !route {
            return DeliveryDialog(title, L10n.t("App 路由未启用，投递暂停。", "Delivery paused. The App route is off.") + "\n\n" + scope,
                                  session: sid, actions: [revoke])
        }
        if valid && enabled == true && ready == true && reason == "ready" {
            return DeliveryDialog(L10n.t("Antigravity 已连接", "Connected to Antigravity"),
                                  scope + "\n\n" + L10n.t("以你的身份发送，可能消耗额度。", "Sending as you may use your quota."),
                                  session: sid, actions: [revoke])
        }
        if valid && enabled == true {
            return DeliveryDialog(L10n.t("已开启，尚未连接", "Enabled, awaiting connection"),
                                  L10n.t("投递暂停。请确认 Antigravity 正在运行，稍后刷新状态。", "Delivery is paused. Make sure Antigravity is running, then refresh the status.") + "\n\n" + scope,
                                  session: sid, actions: [.status, revoke])
        }
        let paused = valid && reason == "host_disabled" && !all
            ? L10n.t("旧版后台投递已停用。", "Legacy background delivery is off.")
            : L10n.t("投递暂停。请检查 Antigravity 和登记配置。", "Delivery paused. Check Antigravity and the registration.")
        return DeliveryDialog(title, paused + "\n\n" + scope, session: sid, actions: [revoke])
    }

    private static func revokeDeliveryDialog(session: String) -> NSAlert {
        let confirm = deliveryAlert(session: session)
        confirm.messageText = session.isEmpty
            ? L10n.t("撤销所有主会话的后台投递？", "Revoke background delivery for all main conversations?")
            : L10n.t("撤销该会话的后台投递？", "Revoke background delivery for this conversation?")
        confirm.informativeText = L10n.t(
            "撤销后，新请求会按原有 App 路由操作输入框。不会重发旧消息。",
            "New requests may use the App composer again. Old messages will not be resent."
        )
        confirm.addButton(withTitle: L10n.t("取消", "Cancel")).keyEquivalent = "\r"
        let revoke = confirm.addButton(withTitle: L10n.t("撤销登记", "Revoke"))
        revoke.keyEquivalent = ""
        revoke.hasDestructiveAction = true
        return confirm
    }

    private func presentAppDelivery(_ state: [String: Any], on win: NSWindow) {
        let dialog = Self.deliveryDialog(state)
        dialog.alert.beginSheetModal(for: win) { [weak self] response in
            guard let self, win.isVisible, let action = dialog.action(for: response) else { return }
            if case .revoke(_, let session) = action {
                Self.revokeDeliveryDialog(session: session).beginSheetModal(for: win) { [weak self] answer in
                    if answer == .alertSecondButtonReturn && win.isVisible { self?.manageAppDelivery(action) }
                }
            } else {
                self.manageAppDelivery(action)
            }
        }
    }

    static func selfTestAppDelivery() -> (Bool, String) {
        let oldLang = L10n.overrideLang
        defer { L10n.overrideLang = oldLang }
        let sid = "11111111-1111-4111-8111-111111111111"
        let name = "agent-synapse-1111111111111111"
        let enable = ["enable", "--all-sessions", "--as-user"]
        let revoke = ["unregister", "--if-id", name]
        for lang in AppLang.allCases {
            L10n.overrideLang = lang
            var state: [String: Any] = ["reason": "not_registered", "ok": true, "selected": false, "appRoute": true,
                                        "enabled": false, "ready": false, "sessionId": "", "sidecarId": ""]
            let initial = deliveryDialog(state)
            guard initial.alert.accessoryView == nil, initial.alert.buttons.count == 2,
                  initial.alert.buttons[0].title == L10n.t("取消", "Cancel"), initial.alert.buttons[0].keyEquivalent == "\r",
                  initial.alert.buttons[1].keyEquivalent.isEmpty, initial.action(for: .alertFirstButtonReturn) == nil,
                  initial.action(for: .cancel) == nil, initial.action(for: .alertSecondButtonReturn)?.arguments == enable,
                  initial.alert.informativeText.contains(L10n.t("今后", "future")),
                  initial.alert.informativeText.contains(L10n.t("以你的身份", "as you")),
                  initial.alert.informativeText.contains(L10n.t("额度", "quota")) else { return (false, "explicit_consent") }
            state["appRoute"] = false
            guard deliveryDialog(state).actions.isEmpty, deliveryDialog([:]).actions.isEmpty else { return (false, "route_or_read_error") }
            state.merge(["selected": true, "appRoute": true, "scope": "all", "sidecarId": name, "reason": "host_disabled"]) { _, new in new }
            let resume = deliveryDialog(state)
            guard resume.action(for: .alertSecondButtonReturn)?.arguments == enable + ["--if-id", name],
                  resume.action(for: .alertThirdButtonReturn)?.arguments == revoke,
                  resume.action(for: .alertFirstButtonReturn) == nil else { return (false, "resume_guard") }
            state.merge(["enabled": true, "reason": "unavailable"]) { _, new in new }
            let pending = deliveryDialog(state)
            guard pending.action(for: .alertSecondButtonReturn) == .status,
                  pending.action(for: .alertThirdButtonReturn)?.arguments == revoke,
                  pending.alert.messageText.contains(L10n.t("尚未连接", "awaiting connection")) else { return (false, "enabled_not_ready") }
            state["reason"] = "ready"
            guard deliveryDialog(state).alert.messageText == pending.alert.messageText else { return (false, "missing_readiness") }
            state["ready"] = true
            let ready = deliveryDialog(state)
            guard ready.alert.messageText == L10n.t("Antigravity 已连接", "Connected to Antigravity"),
                  ready.action(for: .alertSecondButtonReturn)?.arguments == revoke else { return (false, "connected") }
            state["reason"] = "registration_changed"
            guard deliveryDialog(state).actions.isEmpty else { return (false, "registration_changed") }
            state.merge(["sessionId": sid, "reason": "host_disabled", "ready": false, "enabled": false]) { _, new in new }
            guard deliveryDialog(state).actions.isEmpty else { return (false, "scope_conflict") }
            state["scope"] = nil
            let legacy = deliveryDialog(state)
            let confirm = revokeDeliveryDialog(session: sid)
            guard legacy.actions == [.revoke(id: name, session: sid)],
                  let label = legacy.alert.accessoryView as? NSTextField, label.stringValue == sid,
                  label.isSelectable, !label.isEditable, label.frame.width >= label.intrinsicContentSize.width,
                  confirm.buttons[0].keyEquivalent == "\r", confirm.buttons[1].keyEquivalent.isEmpty,
                  (confirm.accessoryView as? NSTextField)?.stringValue == sid else { return (false, "legacy_requires_revoke") }
        }
        return (true, "ok")
    }

    @objc private func handleDisableSelectedAgent() {
        ensureDraftLoaded()
        let enabled = SynapseConfigStore.installedAgents.filter { !draftDisabledAgents.contains($0.id) }
        guard enabled.count > 1 else { return }
        draftDisabledAgents.insert(selectedAgentId)
        if let next = enabled.first(where: { $0.id != selectedAgentId }) {
            selectedAgentId = next.id
            synapseCanvas?.selectedAgentId = next.id
        }
        recomputeDraftDirty()
        lastTransientHint = nil
        refreshRoutingTab()
    }

    @objc func handleDisableSelectedAgentForTest() {
        handleDisableSelectedAgent()
    }

    @objc func handleReenableAgentById(_ agentId: String) {
        ensureDraftLoaded()
        draftDisabledAgents.remove(agentId)
        selectedAgentId = agentId
        synapseCanvas?.selectedAgentId = agentId
        recomputeDraftDirty()
        lastTransientHint = nil
        refreshRoutingTab()
    }

    /// 离线自测 #23：验证控制台禁用 Agent 与宿主 MCP 安全移除闭环（全流程在临时 HOME + SYNAPSE_HOME 中运行，零触碰真机配置）
    static func selfTestDisableAndMCPIntegrationGuards() -> (Bool, String) {
        let fm = FileManager.default
        let tmpRoot = fm.temporaryDirectory.appendingPathComponent("synapse-gui-disable-mcp-\(UUID().uuidString)")
        let tmpHome = tmpRoot.appendingPathComponent("home")
        let tmpSyn = tmpHome.appendingPathComponent(".agent-synapse")
        try? fm.createDirectory(at: tmpSyn, withIntermediateDirectories: true)

        let prevHome = getenv("HOME").map { String(cString: $0) }
        let prevSyn = getenv("SYNAPSE_HOME").map { String(cString: $0) }
        defer {
            if let h = prevHome { setenv("HOME", h, 1) } else { unsetenv("HOME") }
            if let s = prevSyn { setenv("SYNAPSE_HOME", s, 1) } else { unsetenv("SYNAPSE_HOME") }
            LocalEnvironmentDetector.invalidateCache()
            try? fm.removeItem(at: tmpRoot)
        }

        setenv("HOME", tmpHome.path, 1)
        setenv("SYNAPSE_HOME", tmpSyn.path, 1)
        LocalEnvironmentDetector.invalidateCache()

        // 1) 在隔离 HOME 中安装 ZCode.app 与 Antigravity.app 本地应用包并创建真实格式宿主配置；
        //    预置用户既有 Skill 副本，再用 integrate apply --mcp-only 仅写入受托管 MCP（不写新 Skill，也不改动既有 Skill）
        try? fm.createDirectory(at: tmpHome.appendingPathComponent("Applications/ZCode.app"), withIntermediateDirectories: true)
        try? fm.createDirectory(at: tmpHome.appendingPathComponent("Applications/Antigravity.app"), withIntermediateDirectories: true)
        let zcCfgDir = tmpHome.appendingPathComponent(".zcode/cli")
        let agyCfgDir = tmpHome.appendingPathComponent(".gemini/config")
        try? fm.createDirectory(at: zcCfgDir, withIntermediateDirectories: true)
        try? fm.createDirectory(at: agyCfgDir, withIntermediateDirectories: true)
        let zcFile = zcCfgDir.appendingPathComponent("config.json")
        let agyFile = agyCfgDir.appendingPathComponent("mcp_config.json")
        try? "{\"mcp\":{\"servers\":{\"other\":{\"command\":\"echo\"}}}}\n".write(to: zcFile, atomically: true, encoding: .utf8)
        try? "{\"mcpServers\":{\"keep-me\":{\"command\":\"echo\"}}}\n".write(to: agyFile, atomically: true, encoding: .utf8)
        let zcSkill = tmpHome.appendingPathComponent(".zcode/skills/agent-synapse/SKILL.md")
        let agySkill = tmpHome.appendingPathComponent(".gemini/config/skills/agent-synapse/SKILL.md")
        try? fm.createDirectory(at: zcSkill.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? "# preexisting-user-skill-untouched\n".write(to: zcSkill, atomically: true, encoding: .utf8)
        let zcSkillBefore = (try? Data(contentsOf: zcSkill)) ?? Data()

        let applyRes = SynapseConfigStore.runSynapseCLI(["integrate", "apply", "--mcp-only"])
        guard applyRes.exitCode == 0 else { return (false, "initial_apply_failed") }
        guard !fm.fileExists(atPath: agySkill.path),
              ((try? Data(contentsOf: zcSkill)) ?? Data()) == zcSkillBefore else {
            return (false, "mcp_only_apply_unexpectedly_wrote_or_mutated_skill")
        }

        // 初始化保存一份干净的 config.json 基线
        SynapseConfigStore.save(SynapseConfigStore.load())
        let cfgBeforeData = (try? Data(contentsOf: SynapseConfigStore.configURL)) ?? Data()
        let zcBeforeData = (try? Data(contentsOf: zcFile)) ?? Data()

        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let ctrl = MainConsoleWindowController()
        ctrl.disableExpandPersistence = true
        ctrl.buildWindow()
        ctrl.selectedAgentId = "zcode"
        ctrl.refreshRoutingTab()

        // 2) 草稿禁用 + 还原：绝不触碰磁盘（config.json 与宿主 config.json 字节完全不变）
        ctrl.handleDisableSelectedAgentForTest()
        ctrl.handleRevertConfig()
        if ((try? Data(contentsOf: SynapseConfigStore.configURL)) ?? Data()) != cfgBeforeData {
            return (false, "revert_touched_config_disk")
        }
        if ((try? Data(contentsOf: zcFile)) ?? Data()) != zcBeforeData {
            return (false, "revert_touched_host_mcp_disk")
        }

        // 3) 草稿禁用 + 保存时选择「取消」：绝不触碰磁盘，草稿保持未保存态
        ctrl.selectedAgentId = "zcode"
        ctrl.handleDisableSelectedAgentForTest()
        ctrl.disableSaveDecisionProvider = { _ in .cancel }
        ctrl.handleSaveConfig()
        if SynapseConfigStore.disabledAgents().contains("zcode") {
            return (false, "cancel_mutated_saved_disabled_agents")
        }
        if ((try? Data(contentsOf: zcFile)) ?? Data()) != zcBeforeData {
            return (false, "cancel_touched_host_mcp_disk")
        }

        // 4) 保存时选择「仅禁用路由」：写入 config.json 的 disabledAgents，但保留宿主 MCP 配置与 Skill
        ctrl.disableSaveDecisionProvider = { _ in .disableRoutingOnly }
        ctrl.handleSaveConfig()
        guard SynapseConfigStore.disabledAgents().contains("zcode") else {
            return (false, "routing_only_did_not_save_disabled")
        }
        let zcAfterRoutingOnly = (try? String(contentsOf: zcFile, encoding: .utf8)) ?? ""
        guard zcAfterRoutingOnly.contains("\"agent-synapse\"") && fm.fileExists(atPath: zcSkill.path) else {
            return (false, "routing_only_unexpectedly_removed_mcp_or_skill")
        }

        // 5) 恢复启用后再次禁用，选择「禁用并移除托管 MCP」：移除 agent-synapse MCP，保留 other MCP 与 Skill，且提示需重载宿主
        ctrl.handleReenableAgentById("zcode")
        ctrl.enableSaveDecisionProvider = { _ in .enableRoutingOnly }
        ctrl.handleSaveConfig()
        guard !SynapseConfigStore.disabledAgents().contains("zcode") else {
            return (false, "reenable_failed")
        }

        ctrl.selectedAgentId = "zcode"
        ctrl.handleDisableSelectedAgentForTest()
        ctrl.disableSaveDecisionProvider = { _ in .disableAndRemoveMCP }
        ctrl.handleSaveConfig()
        let zcAfterRemove = (try? String(contentsOf: zcFile, encoding: .utf8)) ?? ""
        guard !zcAfterRemove.contains("\"agent-synapse\""),
              zcAfterRemove.contains("\"other\""),
              fm.fileExists(atPath: zcSkill.path) else {
            return (false, "remove_mcp_corrupted_or_deleted_skill")
        }
        let hintAfterRemove = ctrl.saveBarHintLabel?.stringValue ?? ""
        guard hintAfterRemove.contains("重载") || hintAfterRemove.lowercased().contains("reload") else {
            return (false, "missing_host_reload_hint:\(hintAfterRemove)")
        }

        // 6) 全量 integrate apply --mcp-only 绝不静默复活已禁用的 zcode
        _ = SynapseConfigStore.runSynapseCLI(["integrate", "apply", "--mcp-only"])
        let zcAfterFullApply = (try? String(contentsOf: zcFile, encoding: .utf8)) ?? ""
        if zcAfterFullApply.contains("\"agent-synapse\"") {
            return (false, "full_apply_resurrected_disabled_zcode")
        }

        // 7) 用户修改过宿主中的 agent-synapse MCP 时，点「移除 MCP」必须保护保留并给出告警提示（且绝不弹可信旧格式二次确认）
        try? "{\"mcpServers\":{\"keep-me\":{\"command\":\"echo\"},\"agent-synapse\":{\"command\":\"/custom/user/synapse\",\"args\":[\"custom\"]}}}\n"
            .write(to: agyFile, atomically: true, encoding: .utf8)
        var unexpectedSecondConfirm = false
        ctrl.legacyRemovalSecondConfirmProvider = { _ in
            unexpectedSecondConfirm = true
            return true
        }
        ctrl.selectedAgentId = "agy"
        ctrl.removeOnlyConfirmProvider = { _ in true }
        ctrl.handleRemoveSelectedAgentMCP()
        let agyAfterProtected = (try? String(contentsOf: agyFile, encoding: .utf8)) ?? ""
        guard !unexpectedSecondConfirm,
              agyAfterProtected.contains("/custom/user/synapse"),
              ctrl.lastTransientIsWarning else {
            return (false, "modified_user_mcp_not_protected")
        }

        // 8) 真实历史无账本旧格式（受信任 synapse 路径 + 精确 args=["mcp"] + 仅 env.PATH 且 PATH 值与当前进程不同 + 保留注释）：
        //    - 不自动收编、不自动删除；
        //    - 预览含宿主、文件、命令、影响和需重载，绝不泄露环境变量值；
        //    - 二次确认弹窗默认按钮必须是「取消」（绑定回车 \r），取消时零改动；
        //    - 纯禁用路由与已禁用状态下单独移除入口均可用；确认后仅移除该 MCP，保留注释、其他条目与 Skill。
        let fakeLocalBin = tmpHome.appendingPathComponent(".local/bin")
        try? fm.createDirectory(at: fakeLocalBin, withIntermediateDirectories: true)
        let fakeSynapseExe = fakeLocalBin.appendingPathComponent("synapse")
        try? "#!/bin/sh\nexit 0\n".write(to: fakeSynapseExe, atomically: true, encoding: .utf8)
        try? fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeSynapseExe.path)
        let trustedSynBin = fakeSynapseExe.path
        let secretLegacyPath = "/legacy/secret-env-do-not-leak-9981:/usr/local/bin:/usr/bin"
        let legacyZcJSONC = """
        {
          // 历史安装前的用户注释必须保留
          "mcp": {
            "servers": {
              "other": {
                "command": "echo"
              },
              "agent-synapse": {
                "command": "\(trustedSynBin)",
                "args": ["mcp"],
                "env": {
                  "PATH": "\(secretLegacyPath)"
                }
              }
            }
          }
        }
        """
        let ledgerURL = tmpSyn.appendingPathComponent("integrations.json")
        try? fm.removeItem(at: ledgerURL)
        try? legacyZcJSONC.write(to: zcFile, atomically: true, encoding: .utf8)
        let legacyZcBeforeData = (try? Data(contentsOf: zcFile)) ?? Data()

        // 8a) 重新启用 zcode 路由后，在选中态点「移除 MCP」，二次确认选默认「取消」：文件字节不变且不自动收编进账本
        ctrl.handleReenableAgentById("zcode")
        ctrl.enableSaveDecisionProvider = { _ in .enableRoutingOnly }
        ctrl.handleSaveConfig()
        var capturedPreview: LegacyMCPRemovalPreview?
        ctrl.selectedAgentId = "zcode"
        ctrl.removeOnlyConfirmProvider = { _ in true }
        ctrl.legacyRemovalSecondConfirmProvider = { preview in
            capturedPreview = preview
            return false
        }
        ctrl.handleRemoveSelectedAgentMCP()
        guard let preview = capturedPreview else {
            return (false, "legacy_preview_not_offered")
        }
        let alertCheck = preview.buildAlert()
        guard alertCheck.buttons.count == 2,
              alertCheck.buttons[0].keyEquivalent == "\r",
              alertCheck.buttons[1].keyEquivalent.isEmpty else {
            return (false, "legacy_alert_default_button_not_cancel")
        }
        let previewBody = preview.formattedPreviewBody
        guard previewBody.contains("ZCode"),
              previewBody.contains(".zcode/cli/config.json"),
              previewBody.contains("\(trustedSynBin) mcp"),
              (previewBody.contains("保留") || previewBody.lowercased().contains("keeps")),
              (previewBody.contains("重载") || previewBody.lowercased().contains("reload")),
              !previewBody.contains("Skill"),
              !previewBody.contains("secret-env-do-not-leak-9981"),
              !alertCheck.informativeText.contains("secret-env-do-not-leak-9981") else {
            return (false, "legacy_preview_fields_or_env_leak_violation:\(previewBody)")
        }
        if ((try? Data(contentsOf: zcFile)) ?? Data()) != legacyZcBeforeData {
            return (false, "legacy_cancel_modified_host_file")
        }
        if fm.fileExists(atPath: ledgerURL.path) {
            return (false, "legacy_cancel_auto_adopted_ledger")
        }

        // 8b) 对该历史配置执行「仅禁用路由」：路由禁用生效，历史宿主文件字节级零改动
        ctrl.selectedAgentId = "zcode"
        ctrl.handleDisableSelectedAgentForTest()
        ctrl.disableSaveDecisionProvider = { _ in .disableRoutingOnly }
        ctrl.handleSaveConfig()
        guard SynapseConfigStore.disabledAgents().contains("zcode"),
              ((try? Data(contentsOf: zcFile)) ?? Data()) == legacyZcBeforeData else {
            return (false, "legacy_routing_only_disable_failed")
        }

        // 8c) 对已处于禁用态的 zcode 走单独「移除 MCP」入口并在二次确认中明确确认：仅移除 agent-synapse，保留注释、other 与 Skill
        ctrl.removeOnlyConfirmProvider = { _ in true }
        ctrl.legacyRemovalSecondConfirmProvider = { _ in true }
        ctrl.handleRemoveAgentMCP(byId: "zcode")
        let legacyZcAfterConfirm = (try? String(contentsOf: zcFile, encoding: .utf8)) ?? ""
        guard !legacyZcAfterConfirm.contains("\"agent-synapse\""),
              legacyZcAfterConfirm.contains("// 历史安装前的用户注释必须保留"),
              legacyZcAfterConfirm.contains("\"other\""),
              fm.fileExists(atPath: zcSkill.path) else {
            return (false, "legacy_confirmed_remove_corrupted_neighbors_or_skill")
        }
        let hintLegacyRemoved = ctrl.saveBarHintLabel?.stringValue ?? ""
        guard hintLegacyRemoved.contains("重载") || hintLegacyRemoved.lowercased().contains("reload") else {
            return (false, "legacy_confirmed_remove_missing_reload_hint:\(hintLegacyRemoved)")
        }

        // 8d) 即使携带额外字段或自定义参数的历史无账本项（非单一可信旧格式），也绝不提供二次确认强删入口
        try? fm.removeItem(at: ledgerURL)
        let untrustedExtraLegacy = """
        {"mcp":{"servers":{"other":{"command":"echo"},"agent-synapse":{"command":"\(trustedSynBin)","args":["mcp","--extra"],"env":{"PATH":"/usr/bin"}}}}}
        """
        try? untrustedExtraLegacy.write(to: zcFile, atomically: true, encoding: .utf8)
        var extraPrompted = false
        ctrl.legacyRemovalSecondConfirmProvider = { _ in
            extraPrompted = true
            return true
        }
        ctrl.handleRemoveAgentMCP(byId: "zcode")
        let afterExtra = (try? String(contentsOf: zcFile, encoding: .utf8)) ?? ""
        guard !extraPrompted,
              afterExtra.contains("\"--extra\""),
              ctrl.lastTransientIsWarning else {
            return (false, "untrusted_extra_arg_legacy_not_refused")
        }

        return (true, "ok")
    }

    @objc private func handleReenableAgent(_ sender: NSButton) {
        ensureDraftLoaded()
        guard let agentId = sender.identifier?.rawValue, !agentId.isEmpty else { return }
        draftDisabledAgents.remove(agentId)
        selectedAgentId = agentId
        synapseCanvas?.selectedAgentId = agentId
        recomputeDraftDirty()
        lastTransientHint = nil
        synapseCanvas?.triggerBurst(agentId: agentId)
        refreshRoutingTab()
    }

    private func promptDisableSaveDecision(for metas: [AgentMeta]) -> DisableSaveDecision {
        if let provider = disableSaveDecisionProvider {
            return provider(metas)
        }
        let names = metas.map(\.title).joined(separator: "、")
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = L10n.t(
            "保存禁用 \(names)：是否同时移除宿主中的 agent-synapse MCP？",
            "Disabling \(names): Also remove agent-synapse MCP from host config?"
        )
        alert.informativeText = L10n.t(
            "• 禁用并移除托管 MCP：仅移除由 Synapse 安装且未被你修改过的 agent-synapse MCP 配置（保留自定义配置、其他 MCP、登录态与会话历史；已打开的宿主需重载/重启后生效）。\n• 仅禁用路由：只阻止 Synapse 向该 Agent 派单/回传，不改宿主配置文件。",
            "• Disable & Remove Managed MCP: removes only unmodified Synapse-installed agent-synapse MCP (preserves custom entries, other MCPs, login state & session history; running hosts require reload/restart).\n• Disable Routing Only: blocks Synapse routing without touching host config files."
        )
        alert.addButton(withTitle: L10n.t("禁用并移除托管 MCP", "Disable & Remove Managed MCP"))
        alert.addButton(withTitle: L10n.t("仅禁用路由（保留宿主 MCP）", "Disable Routing Only (Keep Host MCP)"))
        alert.addButton(withTitle: L10n.t("取消", "Cancel"))
        let resp = alert.runModal()
        switch resp {
        case .alertFirstButtonReturn:
            return .disableAndRemoveMCP
        case .alertSecondButtonReturn:
            return .disableRoutingOnly
        default:
            return .cancel
        }
    }

    private func promptEnableSaveDecision(for metas: [AgentMeta]) -> EnableSaveDecision {
        if let provider = enableSaveDecisionProvider {
            return provider(metas)
        }
        let names = metas.map(\.title).joined(separator: "、")
        let alert = NSAlert()
        alert.alertStyle = .informational
        alert.messageText = L10n.t(
            "重新启用 \(names)：是否同时恢复接入宿主 MCP？",
            "Re-enabling \(names): Also reconnect agent-synapse MCP?"
        )
        alert.informativeText = L10n.t(
            "检测到 \(names) 当前未配置 agent-synapse MCP。你可以选择同时写入 MCP 配置（已打开的宿主需重载/重启后生效），或仅恢复 Synapse 路由而不改动宿主文件。",
            "\(names) currently has no agent-synapse MCP entry. Choose whether to also write MCP config (running hosts require reload/restart) or only restore routing."
        )
        alert.addButton(withTitle: L10n.t("启用并接入宿主 MCP", "Enable & Connect Host MCP"))
        alert.addButton(withTitle: L10n.t("仅启用路由（不改宿主配置）", "Enable Routing Only"))
        alert.addButton(withTitle: L10n.t("取消", "Cancel"))
        let resp = alert.runModal()
        switch resp {
        case .alertFirstButtonReturn:
            return .enableAndApplyMCP
        case .alertSecondButtonReturn:
            return .enableRoutingOnly
        default:
            return .cancel
        }
    }

    private func promptLegacyMCPRemovalSecondConfirmation(_ preview: LegacyMCPRemovalPreview) -> Bool {
        if let provider = legacyRemovalSecondConfirmProvider {
            return provider(preview)
        }
        let alert = preview.buildAlert()
        // 第一按钮为「取消（保留配置）」（默认回车），仅明确点击第二按钮才返回 true
        return alert.runModal() == .alertSecondButtonReturn
    }

    private func summarizeMCPRemovalResults(_ ids: [String]) -> (text: String, isWarning: Bool) {
        var removedTitles: [String] = []
        var cancelledLegacyTitles: [String] = []
        var protectedNotes: [String] = []
        var failedNotes: [String] = []

        for hid in ids {
            let res = SynapseConfigStore.runSynapseCLI(["integrate", "remove", "--host", hid, "--mcp-only"])
            let resultsArr = (res.json?["results"] as? [[String: Any]]) ?? []
            let first = resultsArr.first ?? [:]
            let title = (first["title"] as? String) ?? hid
            let mcpCode = (first["mcp"] as? String) ?? (res.exitCode == 0 ? "absent" : "cli_failed")
            if mcpCode == "removed" {
                removedTitles.append(title)
            } else if mcpCode == "absent" {
                continue
            } else if mcpCode == "refused_unverified_provenance",
                      (first["legacyConfirmable"] as? Bool) == true,
                      let previewDict = first["legacyPreview"] as? [String: Any],
                      let preview = LegacyMCPRemovalPreview(dict: previewDict) {
                if !promptLegacyMCPRemovalSecondConfirmation(preview) {
                    cancelledLegacyTitles.append(title)
                    continue
                }
                let confirmedRes = SynapseConfigStore.runSynapseCLI([
                    "integrate", "remove", "--host", hid, "--mcp-only", "--confirm-legacy", preview.confirmToken,
                ])
                let cFirst = ((confirmedRes.json?["results"] as? [[String: Any]]) ?? []).first ?? [:]
                let cTitle = (cFirst["title"] as? String) ?? title
                let cCode = (cFirst["mcp"] as? String) ?? "cli_failed"
                if cCode == "removed" {
                    removedTitles.append(cTitle)
                } else if cCode.hasPrefix("refused_modified") || cCode.hasPrefix("refused_unverified") || cCode == "refused_shared_config_in_use" {
                    protectedNotes.append("\(cTitle)(\(cCode))")
                } else {
                    failedNotes.append("\(cTitle)(\(cCode))")
                }
            } else if mcpCode.hasPrefix("refused_modified") || mcpCode.hasPrefix("refused_unverified") || mcpCode == "refused_shared_config_in_use" {
                protectedNotes.append("\(title)(\(mcpCode))")
            } else {
                failedNotes.append("\(title)(\(mcpCode))")
            }
        }

        if !failedNotes.isEmpty {
            return (
                L10n.t(
                    "⚠ 宿主 MCP 移除失败：\(failedNotes.joined(separator: "、"))（原配置已保护保留，请检查语法/权限或并发变更后重试）",
                    "⚠ Host MCP removal failed: \(failedNotes.joined(separator: ", ")) (original config preserved; check syntax/permissions or concurrent edits)"
                ),
                true
            )
        }
        if !removedTitles.isEmpty && (!protectedNotes.isEmpty || !cancelledLegacyTitles.isEmpty) {
            var tailParts: [String] = []
            if !cancelledLegacyTitles.isEmpty {
                tailParts.append(L10n.t("已取消移除：\(cancelledLegacyTitles.joined(separator: "、"))", "cancelled: \(cancelledLegacyTitles.joined(separator: ", "))"))
            }
            if !protectedNotes.isEmpty {
                tailParts.append(L10n.t("已保护保留：\(protectedNotes.joined(separator: "、"))", "preserved: \(protectedNotes.joined(separator: ", "))"))
            }
            return (
                L10n.t(
                    "已从配置移除 \(removedTitles.joined(separator: "、")) 的 MCP（需重载/重启宿主生效）；\(tailParts.joined(separator: "；"))",
                    "Removed MCP from \(removedTitles.joined(separator: ", ")) (reload/restart host to take effect); \(tailParts.joined(separator: "; "))"
                ),
                false
            )
        }
        if !removedTitles.isEmpty {
            return (
                L10n.t(
                    "已从配置文件移除 \(removedTitles.joined(separator: "、")) 的 agent-synapse MCP（自定义配置与会话历史已保留；已打开的宿主需重载/重启后生效）",
                    "Removed agent-synapse MCP from \(removedTitles.joined(separator: ", ")) config (custom configs & history kept; reload/restart running host to take effect)"
                ),
                false
            )
        }
        if !cancelledLegacyTitles.isEmpty && protectedNotes.isEmpty {
            return (
                L10n.t(
                    "已取消移除历史 MCP 配置：\(cancelledLegacyTitles.joined(separator: "、"))（原配置文件未改动）",
                    "Cancelled legacy MCP removal for \(cancelledLegacyTitles.joined(separator: ", ")) (config file unchanged)"
                ),
                false
            )
        }
        if !protectedNotes.isEmpty {
            return (
                L10n.t(
                    "⚠ 已保护保留未自动删除的 MCP 配置：\(protectedNotes.joined(separator: "、"))（不删除用户自定义/无归属/共享配置）",
                    "⚠ Protected & kept MCP config: \(protectedNotes.joined(separator: ", ")) (custom/unowned/shared entries are never deleted)"
                ),
                true
            )
        }
        return (
            L10n.t("宿主配置文件中无托管的 agent-synapse MCP，未改动宿主文件", "No managed agent-synapse MCP present in host config"),
            false
        )
    }

    func handleRemoveAgentMCP(byId agentId: String) {
        ensureDraftLoaded()
        guard let meta = SynapseConfigStore.agents.first(where: { $0.id == agentId }) else { return }
        let confirmed: Bool
        if let provider = removeOnlyConfirmProvider {
            confirmed = provider(meta)
        } else {
            let alert = NSAlert()
            alert.alertStyle = .informational
            alert.messageText = L10n.t(
                "仅移除 \(meta.title) 中的 agent-synapse MCP？",
                "Remove agent-synapse MCP from \(meta.title)?"
            )
            alert.informativeText = L10n.t(
                "只移除可确认由 Synapse 安装且未改动的配置。保留其他 MCP、自定义设置、登录状态和会话记录。已打开的 \(meta.title) 需要重新加载或重启。",
                "Only an unchanged Synapse installation can be removed. Other MCPs, settings, sign-in and history are preserved. Reload or restart \(meta.title) to apply."
            )
            alert.addButton(withTitle: L10n.t("继续检查并移除 MCP", "Check & Remove MCP"))
            alert.addButton(withTitle: L10n.t("取消", "Cancel"))
            confirmed = (alert.runModal() == .alertFirstButtonReturn)
        }
        guard confirmed else { return }
        let summary = summarizeMCPRemovalResults([meta.id])
        flashConfigSaved(summary.text, isWarning: summary.isWarning)
        refreshRoutingTab()
        refreshHostIntegrationStatus(force: true)
    }

    @objc func handleRemoveSelectedAgentMCP() {
        handleRemoveAgentMCP(byId: selectedAgentId)
    }

    @objc private func handleRemoveDisabledAgentMCP(_ sender: NSButton) {
        guard let agentId = sender.identifier?.rawValue, !agentId.isEmpty else { return }
        handleRemoveAgentMCP(byId: agentId)
    }

    @objc func handleSaveConfig() {
        ensureDraftLoaded()
        if let meta = SynapseConfigStore.installedAgents.first(where: { $0.id == selectedAgentId }),
           draftMode(for: meta.id) == "acp",
           let field = inspectorACPField {
            draftACPCommands[meta.id] = field.stringValue
        }
        let savedDisabled = SynapseConfigStore.disabledAgents()
        let newlyDisabledIds = draftDisabledAgents.subtracting(savedDisabled).sorted()
        let newlyEnabledIds = savedDisabled.subtracting(draftDisabledAgents).sorted()
        let allMetas = SynapseConfigStore.agents

        var shouldRemoveMCPIds: [String] = []
        if !newlyDisabledIds.isEmpty {
            let metas = newlyDisabledIds.compactMap { id in allMetas.first(where: { $0.id == id }) }
            let decision = promptDisableSaveDecision(for: metas)
            switch decision {
            case .cancel:
                // 取消草稿保存：绝不触碰 config.json 或任何宿主配置文件
                return
            case .disableRoutingOnly:
                shouldRemoveMCPIds = []
            case .disableAndRemoveMCP:
                shouldRemoveMCPIds = newlyDisabledIds
            }
        }

        var shouldApplyMCPIds: [String] = []
        if !newlyEnabledIds.isEmpty {
            var missingMCPIds: [String] = []
            for hid in newlyEnabledIds {
                let st = SynapseConfigStore.runSynapseCLI(["integrate", "status", "--host", hid])
                let hosts = (st.json?["hosts"] as? [[String: Any]]) ?? []
                let mcpConfigured = (hosts.first?["mcpConfigured"] as? Bool) ?? false
                if !mcpConfigured {
                    missingMCPIds.append(hid)
                }
            }
            if !missingMCPIds.isEmpty {
                let metas = missingMCPIds.compactMap { id in allMetas.first(where: { $0.id == id }) }
                let decision = promptEnableSaveDecision(for: metas)
                switch decision {
                case .cancel:
                    return
                case .enableRoutingOnly:
                    shouldApplyMCPIds = []
                case .enableAndApplyMCP:
                    shouldApplyMCPIds = missingMCPIds
                }
            }
        }

        SynapseConfigStore.saveRoutingBatch(
            modes: draftModes,
            apps: draftApps,
            terminals: draftTerminals,
            acpCommands: draftACPCommands,
            disabledAgents: draftDisabledAgents,
            minIdle: draftMinIdle,
            timeout: draftIdleTimeout
        )
        reloadDraftFromDisk()
        synapseCanvas?.triggerBurst(agentId: nil)

        let displayCfg = LocalEnvironmentDetector.shortenHomePath(SynapseConfigStore.configURL.path)
        if !shouldRemoveMCPIds.isEmpty {
            let remSummary = summarizeMCPRemovalResults(shouldRemoveMCPIds)
            flashConfigSaved(remSummary.text, isWarning: remSummary.isWarning)
            refreshHostIntegrationStatus(force: true)
        } else if !shouldApplyMCPIds.isEmpty {
            var appliedTitles: [String] = []
            var errTitles: [String] = []
            for hid in shouldApplyMCPIds {
                let res = SynapseConfigStore.runSynapseCLI(["integrate", "apply", "--host", hid, "--mcp-only"])
                let okFlag = (res.json?["ok"] as? Bool) ?? (res.exitCode == 0)
                let first = ((res.json?["results"] as? [[String: Any]]) ?? []).first ?? [:]
                let title = (first["title"] as? String) ?? hid
                if res.exitCode == 0 && okFlag {
                    appliedTitles.append(title)
                } else {
                    errTitles.append(title)
                }
            }
            if !errTitles.isEmpty {
                flashConfigSaved(
                    L10n.t("⚠ 已启用路由，但接入 MCP 失败：\(errTitles.joined(separator: "、"))", "⚠ Routing enabled, but MCP apply failed: \(errTitles.joined(separator: ", "))"),
                    isWarning: true
                )
            } else {
                flashConfigSaved(
                    L10n.t("已启用并写入 \(appliedTitles.joined(separator: "、")) 的 MCP 配置（已打开的宿主需重载/重启后生效）", "Enabled & connected MCP for \(appliedTitles.joined(separator: ", ")) (reload/restart running host)"),
                    isWarning: false
                )
            }
            refreshHostIntegrationStatus(force: true)
        } else {
            flashConfigSaved(L10n.t("已保存配置到 \(displayCfg)", "Saved to \(displayCfg)"), isWarning: false)
            if !newlyDisabledIds.isEmpty || !newlyEnabledIds.isEmpty {
                refreshHostIntegrationStatus(force: true)
            }
        }
        refreshRoutingTab()
    }

    @objc func handleRevertConfig() {
        reloadDraftFromDisk()
        flashConfigSaved(L10n.t("已还原为上次保存的配置", "Reverted to saved configuration"), isWarning: false)
        refreshRoutingTab()
    }

    private func flashConfigSaved(_ text: String, isWarning: Bool = false) {
        let msg = isWarning ? text : ("✓ " + text)
        lastTransientHint = msg
        lastTransientIsWarning = isWarning
        saveBarHintLabel?.stringValue = msg
        saveBarHintLabel?.textColor = isWarning ? accentAmber : accentGreen
    }

    @objc private func handleRevealConfig() {
        let url = SynapseConfigStore.configURL
        if !FileManager.default.fileExists(atPath: url.path) {
            SynapseConfigStore.save(SynapseConfigStore.load())
        }
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    @objc private func handleTaskGroupChanged(_ sender: NSPopUpButton) {
        let modes = SynapseConfigStore.validTaskGroupModes
        let idx = sender.indexOfSelectedItem
        guard idx >= 0 && idx < modes.count else { return }
        let prevMode = effectiveTaskGroupMode()
        let nextMode = modes[idx]
        lastReadBatch = []
        renderGroupModeOverride = nil
        SynapseConfigStore.setTaskGroupBy(nextMode)
        searchExpandedAllInGroup.removeAll()
        if (prevMode == "conversation") != (nextMode == "conversation") {
            expandedDetailKey = nil
            currentDetailLoadToken &+= 1
        }
        if nextMode == "conversation" && recentConversationsCache.isEmpty {
            recentConversationsCache = ConversationRecord.loadAll(limit: Int.max)
        }
        refreshTasksTab(tasks: recentTasksCache, force: true)
        if nextMode == "conversation" && window?.isVisible == true {
            refreshAll()
        }
    }

    @objc private func handleTaskStatusFilterChanged(_ sender: NSSegmentedControl) {
        switch sender.selectedSegment {
        case 1: taskStatusFilter = .active
        case 2: taskStatusFilter = .attention
        default: taskStatusFilter = .all
        }
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleResetStatusFilter() {
        taskStatusFilter = .all
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleGroupHistoryButton(_ sender: NSButton) {
        guard let info = groupHistoryActionMap[sender.tag] else { return }
        if info.expand {
            expandGroupHistory(groupKey: info.groupKey, mode: info.mode)
        } else {
            collapseGroupHistory(groupKey: info.groupKey, mode: info.mode)
        }
    }

    @objc private func handleSearchRestButton(_ sender: NSButton) {
        guard let hKey = searchRestActionMap[sender.tag] else { return }
        searchExpandedAllInGroup.insert(hKey)
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleCopyTaskId(_ sender: NSButton) {
        guard let tid = copyIdActionMap[sender.tag], !tid.isEmpty else { return }
        if let hook = copyTaskIdHandlerForTesting {
            hook(tid)
        } else {
            let pb = NSPasteboard.general
            pb.clearContents()
            pb.setString(tid, forType: .string)
        }
        let origTitle = sender.title
        sender.title = L10n.t("已复制 ✓", "Copied ✓")
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.4) { [weak sender] in
            if sender?.title == L10n.t("已复制 ✓", "Copied ✓") {
                sender?.title = origTitle
            }
        }
    }

    @objc private func handleReplyConversationMessage(_ sender: NSButton) {
        guard let rawId = sender.identifier?.rawValue else { return }
        let parts = rawId.split(separator: "|", maxSplits: 1).map(String.init)
        guard parts.count == 2, !parts[0].isEmpty, !parts[1].isEmpty else { return }
        let msgId = parts[0]
        let senderSpec = parts[1]

        let alert = NSAlert()
        alert.messageText = L10n.t("回复对话消息", "Reply to Conversation Message")
        alert.informativeText = L10n.t("将按当前用户路由配置回复消息 \(msgId)", "Will reply to \(msgId) strictly obeying your configured route")
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 340, height: 24))
        input.placeholderString = L10n.t("输入回复内容…", "Enter reply text…")
        alert.accessoryView = input
        alert.addButton(withTitle: L10n.t("发送回复", "Send Reply"))
        alert.addButton(withTitle: L10n.t("取消", "Cancel"))
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let replyText = input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !replyText.isEmpty, let cli = synapseCLIPath() else { return }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: cli)
            proc.arguments = ["reply", "--to-message", msgId, "--from", senderSpec, "--text", replyText]
            proc.standardOutput = Pipe()
            proc.standardError = Pipe()
            try? proc.run()
            proc.waitUntilExit()
            DispatchQueue.main.async {
                self?.refreshAll(forceTasksRedraw: true)
            }
        }
    }

    @objc private func handleTaskSearchChanged(_ sender: NSSearchField) {
        taskSearchQuery = sender.stringValue
        searchExpandedAllInGroup.removeAll()
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleTaskScopeChanged(_ sender: NSSegmentedControl) {
        showArchivedTasks = (sender.selectedSegment == 1)
        expandedDetailKey = nil
        currentDetailLoadToken &+= 1
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    /// 统一规范身份键归档 / 恢复：支持目标会话、源会话与多轮对话，严格按当前归档范围操作，绝不跨范围或按展示名误伤
    @objc private func handleToggleGroupArchive(_ sender: NSButton) {
        guard let info = groupArchiveActionMap[sender.tag] else { return }
        let runOp = {
            if info.isConversation, let cid = info.conversationId {
                _ = SynapseConfigStore.setConversationScopeArchived(
                    conversationId: cid,
                    archived: info.targetArchived,
                    scopeArchived: info.scopeArchived
                )
            } else {
                _ = SynapseConfigStore.setGroupArchived(
                    groupKey: info.groupKey,
                    groupMode: info.groupMode,
                    archived: info.targetArchived,
                    scopeArchived: info.scopeArchived
                )
            }
        }
        let reloadUI = { [weak self] in
            guard let self else { return }
            self.expandedDetailKey = nil
            self.currentDetailLoadToken &+= 1
            if self.window?.isVisible == true && !self.disableExpandPersistence {
                self.refreshAll(forceTasksRedraw: true)
            } else {
                self.recentTasksCache = DispatchTaskSummary.loadRecentFast(limit: Int.max)
                if info.isConversation || self.effectiveTaskGroupMode() == "conversation" {
                    self.recentConversationsCache = ConversationRecord.loadAll(limit: Int.max)
                }
                self.refreshTasksTab(tasks: self.recentTasksCache, force: true)
            }
        }

        if disableExpandPersistence || window?.isVisible != true {
            runOp()
            reloadUI()
        } else {
            DispatchQueue.global(qos: .userInitiated).async {
                runOp()
                DispatchQueue.main.async { reloadUI() }
            }
        }
    }

    @objc private func handleTaskBulkArchiveOrPurge() {
        if showArchivedTasks {
            let count = recentTasksCache.filter(\.isSynapseArchived).count
            guard count > 0 else {
                taskSummaryLabel?.stringValue = L10n.t("已归档列表为空，无需清空", "No archived records to purge")
                return
            }
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = L10n.t("永久删除全部已归档记录？", "Permanently delete all archived records?")
            alert.informativeText = L10n.t(
                "将永久删除 \(count) 条已归档派单及对应过程文件，此操作不可撤销。未归档列表和运行中任务不受影响。",
                "This permanently deletes \(count) archived dispatch record(s) and their files. This cannot be undone."
            )
            alert.addButton(withTitle: L10n.t("永久删除", "Delete Permanently"))
            alert.addButton(withTitle: L10n.t("取消", "Cancel"))
            alert.buttons.first?.hasDestructiveAction = true
            guard alert.runModal() == .alertFirstButtonReturn else { return }

            taskClearButton?.isEnabled = false
            DispatchQueue.global(qos: .utility).async { [weak self] in
                let res = SynapseConfigStore.purgeArchivedTasks()
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.taskClearButton?.isEnabled = true
                    self.refreshAll(forceTasksRedraw: true)
                    let kb = max(0, Int(res.freedBytes / 1024))
                    self.taskSummaryLabel?.stringValue = L10n.t(
                        "✓ 已永久删除 \(res.removedDispatches) 条归档记录（释放 \(kb) KB）",
                        "✓ Permanently deleted \(res.removedDispatches) archived record(s) (\(kb) KB freed)"
                    )
                }
            }
        } else {
            let groupMode = effectiveTaskGroupMode()
            let isConvMode = (groupMode == "conversation")
            let preview = SynapseConfigStore.archiveCompletedSessions(by: groupMode, dryRun: true)
            guard preview.1 > 0 else {
                taskSummaryLabel?.stringValue = isConvMode
                    ? L10n.t("暂无可归档的对话（对话内仍有运行中任务的不会归档）", "No conversations ready to archive (active conversations are skipped)")
                    : L10n.t("暂无可归档的会话（会话内仍有运行中派单的不会归档）", "No sessions ready to archive (sessions with running dispatches are skipped)")
                return
            }
            let alert = NSAlert()
            alert.alertStyle = .informational
            let unitZh = isConvMode ? "对话" : "会话"
            let unitEn = isConvMode ? "conversation(s)" : "session(s)"
            alert.messageText = L10n.t("归档已完成的\(unitZh)？", "Archive completed \(unitEn)?")
            alert.informativeText = L10n.t(
                "将整体归档 \(preview.0) 个\(unitZh)（共 \(preview.1) 条任务）。只有\(unitZh)内所有任务都已结束才会归档；仍有运行中或待重试任务的\(unitZh)保持不动。不删除磁盘文件，可在「已归档」里恢复。",
                "Archives \(preview.0) whole \(unitEn) (\(preview.1) dispatches). Active or deferred ones remain untouched. Files are kept and can be restored from Archived."
            )
            alert.addButton(withTitle: L10n.t("归档", "Archive"))
            alert.addButton(withTitle: L10n.t("取消", "Cancel"))
            guard alert.runModal() == .alertFirstButtonReturn else { return }

            taskClearButton?.isEnabled = false
            DispatchQueue.global(qos: .utility).async { [weak self] in
                let r = SynapseConfigStore.archiveCompletedSessions(by: groupMode)
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.taskClearButton?.isEnabled = true
                    self.refreshAll(forceTasksRedraw: true)
                    self.taskSummaryLabel?.stringValue = L10n.t(
                        "✓ 已归档 \(r.sessions) 个\(unitZh)（\(r.dispatches) 条任务），可在「已归档」恢复",
                        "✓ Archived \(r.sessions) \(unitEn) (\(r.dispatches) tasks); restore from Archived"
                    )
                }
            }
        }
    }

    @objc private func handleOpenDispatchesDir() {
        let url = SynapseConfigStore.dispatchesURL
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        NSWorkspace.shared.open(url)
    }

    @objc private func handleTaskActionButton(_ sender: NSButton) {
        if let entry = jumpTaskActionMap[sender.tag] {
            performTaskJump(entry.task)
            return
        }
        let idx = sender.tag
        guard idx >= 0 && idx < displayedTasksCache.count else { return }
        performTaskJump(displayedTasksCache[idx])
    }

    @objc private func handleCallerSessionJumpButton(_ sender: NSButton) {
        if let entry = jumpTaskActionMap[sender.tag] {
            performCallerSessionJump(entry.task)
            return
        }
        let idx = sender.tag
        guard idx >= 0 && idx < displayedTasksCache.count else { return }
        performCallerSessionJump(displayedTasksCache[idx])
    }

    func performCallerSessionJump(_ task: DispatchTaskSummary) {
        if let hook = jumpHandlerOverrideForTesting {
            hook("caller", task)
            return
        }
        let agent = task.callerAgent
        guard agent != "cli" else { return }
        let mode = SynapseConfigStore.currentMode(for: agent)
        let preferredTerm = SynapseConfigStore.currentTerminal(for: agent)
        let sid = task.callerSession

        if mode == "tui", !sid.isEmpty, (agent == "claude" || agent == "codex") {
            let safeSid = sid.replacingOccurrences(of: "'", with: "'\\''")
            let cmd = (agent == "claude") ? "claude --resume '\(safeSid)'" : "codex resume '\(safeSid)'"
            taskSummaryLabel?.stringValue = L10n.t("正在 \(preferredTerm) 新标签进入源会话…", "Opening source session in new \(preferredTerm) tab…")
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                let res = AXTreeReader.openTerminalNewTabAndRun(appName: preferredTerm, command: cmd)
                DispatchQueue.main.async {
                    if res.ok {
                        self?.taskSummaryLabel?.stringValue = L10n.t(
                            "✓ 已在 \(preferredTerm) 新标签进入 \(agent) 源会话",
                            "✓ Opened \(agent) source session in new \(preferredTerm) tab"
                        )
                    } else if res.detail == "wave_new_tab_not_confirmed" {
                        self?.taskSummaryLabel?.stringValue = L10n.t(
                            "未确认 \(preferredTerm) 打开新标签，已安全中止（未写入原终端）",
                            "New \(preferredTerm) tab not confirmed; aborted safely without typing into current pane"
                        )
                    } else {
                        self?.taskSummaryLabel?.stringValue = L10n.t(
                            "无法在 \(preferredTerm) 打开源会话（\(res.detail ?? "未运行")）",
                            "Failed to open source session in \(preferredTerm) (\(res.detail ?? "not running"))"
                        )
                    }
                }
            }
            return
        }

        let callerApp = SynapseConfigStore.currentApp(for: agent)
        let sessTitle = task.callerTitle
        taskSummaryLabel?.stringValue = L10n.t(
            "正在切到 \(callerApp) 源会话窗口（仅定位到会话，不定位单条任务）…",
            "Opening \(callerApp) source session window (session level only)…"
        )
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let res = AXTreeReader.jumpToSession(appName: callerApp, sessionTitle: sessTitle)
            DispatchQueue.main.async {
                if !res.ok {
                    self?.taskSummaryLabel?.stringValue = L10n.t(
                        "无法打开 \(callerApp)（\(res.detail ?? "未运行")）",
                        "Failed to open \(callerApp) (\(res.detail ?? "not running"))"
                    )
                } else if res.detail == "focused_app_only", let st = sessTitle {
                    self?.taskSummaryLabel?.stringValue = L10n.t(
                        "已切到 \(callerApp) 窗口，但左侧栏未见「\(st)」（可能已折叠或归档）",
                        "Opened \(callerApp), but '\(st)' was not visible in sidebar (collapsed or archived)"
                    )
                }
            }
        }
    }

    func performTaskJump(_ task: DispatchTaskSummary) {
        if let hook = jumpHandlerOverrideForTesting {
            hook("target", task)
            return
        }
        let targetMode = SynapseConfigStore.currentMode(for: task.targetAgent)
        let preferredTerm = SynapseConfigStore.currentTerminal(for: task.targetAgent)

        if (task.isProtocolCLI || targetMode == "tui"), let cmd = task.cliResumeCommand {
            taskSummaryLabel?.stringValue = L10n.t("正在 \(preferredTerm) 新标签进入会话…", "Opening new tab in \(preferredTerm)…")
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                let res = AXTreeReader.openTerminalNewTabAndRun(appName: preferredTerm, command: cmd)
                DispatchQueue.main.async {
                    if res.ok {
                        self?.taskSummaryLabel?.stringValue = L10n.t(
                            "✓ 已在 \(preferredTerm) 新标签进入 \(task.targetAgent) 会话",
                            "✓ Opened \(task.targetAgent) session in new \(preferredTerm) tab"
                        )
                    } else if res.detail == "wave_new_tab_not_confirmed" {
                        self?.taskSummaryLabel?.stringValue = L10n.t(
                            "未确认 \(preferredTerm) 打开新标签，已安全中止（未写入原终端）",
                            "New \(preferredTerm) tab not confirmed; aborted safely without typing into current pane"
                        )
                    } else {
                        self?.taskSummaryLabel?.stringValue = L10n.t(
                            "无法在 \(preferredTerm) 打开会话（\(res.detail ?? "未运行")）",
                            "Failed to open session in \(preferredTerm) (\(res.detail ?? "not running"))"
                        )
                    }
                }
            }
            return
        }

        // 桌面 App 会话：后台线程执行（若 App 未打开会自动拉起，不阻塞主界面），明确告知仅切到会话窗口、不冒称精确定位到具体任务
        let targetApp = task.targetAppName
        let sessTitle = task.sessionTitle
        taskSummaryLabel?.stringValue = L10n.t(
            "正在切到 \(targetApp) 会话窗口（仅定位到会话，不定位单条任务）…",
            "Opening \(targetApp) session window (session level only)…"
        )
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let res = AXTreeReader.jumpToSession(appName: targetApp, sessionTitle: sessTitle)
            DispatchQueue.main.async {
                if !res.ok {
                    self?.taskSummaryLabel?.stringValue = L10n.t(
                        "无法打开 \(targetApp)（\(res.detail ?? "未运行")）",
                        "Failed to open \(targetApp) (\(res.detail ?? "not running"))"
                    )
                } else if res.detail == "focused_app_only", let st = sessTitle {
                    self?.taskSummaryLabel?.stringValue = L10n.t(
                        "已切到 \(targetApp) 窗口，但左侧栏未见「\(st)」（可能已折叠或归档）",
                        "Opened \(targetApp), but '\(st)' was not visible in sidebar (collapsed or archived)"
                    )
                }
            }
        }
    }

    @objc private func openAccessibility() {
        _ = Permissions.check(prompt: true)
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
            NSWorkspace.shared.open(url)
        }
        refreshAll()
    }

    @objc private func openScreenRecording() {
        _ = CGRequestScreenCaptureAccess()
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
            NSWorkspace.shared.open(url)
        }
        refreshAll()
    }

    @objc private func handleResetStaleTCC() {
        let bundleId = Bundle.main.bundleIdentifier ?? "local.agent-synapse"
        for service in ["Accessibility", "ScreenCapture"] {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/tccutil")
            p.arguments = ["reset", service, bundleId]
            try? p.run()
            p.waitUntilExit()
        }
        permHintLabel?.stringValue = L10n.t(
            "✓ 已清空旧授权记录！请点上方两个「去授权」重新勾选，最后点「重启生效」。",
            "✓ Stale TCC entries cleared! Click both 'Authorize' buttons above, then click 'Relaunch'."
        )
        permHintLabel?.textColor = accentGreen
        refreshAll()
    }

    @objc private func handleRevealApp() {
        let url = URL(fileURLWithPath: Bundle.main.bundlePath)
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    @objc private func handleManualRefresh() {
        LocalEnvironmentDetector.invalidateCache()
        inspectorAppPopupKey = ""
        // 保持当前列表立即可见（不清空、不白屏、不丢 lastKnownGood），首屏立即可响应本地新增/更新/删除，同时后台强制重新富化会话名与本机宿主集合
        refreshAll(forceTasksRedraw: true, forceMetaRefresh: true)
        refreshHostIntegrationStatus(force: true)
    }

    @objc private func handleRelaunch() {
        let pid = ProcessInfo.processInfo.processIdentifier
        let bundlePath = Bundle.main.bundlePath
        let script = """
        nohup /bin/sh -c 'while kill -0 "$1" 2>/dev/null; do sleep 0.1; done; sleep 0.15; /usr/bin/open -n "$2"' _ "$1" "$2" </dev/null >/dev/null 2>&1 &
        """
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/sh")
        proc.arguments = ["-c", script, "_", "\(pid)", bundlePath]
        try? proc.run()
        proc.waitUntilExit()
        NSApp.terminate(nil)
    }
}

// MARK: - 原生 UNUserNotificationCenter 通知中心（自带 AgentSynapse.app 图标、支持按 ID 去重、定向撤回与测试隔离）

protocol SynapseNotificationBackend {
    func post(identifier: String, title: String, subtitle: String, body: String, taskId: String?) -> ActionResultDTO
    func dismiss(identifier: String) -> ActionResultDTO
}

final class SynapseNotificationCenter: NSObject, UNUserNotificationCenterDelegate {
    static let shared = SynapseNotificationCenter()
    static let fallbackIdPrefix = "synapse-fallback-"

    var onOpenTask: ((String?) -> Void)?
    var testBackend: SynapseNotificationBackend?

    private var hasBundle: Bool {
        Bundle.main.bundleIdentifier != nil && Bundle.main.bundlePath.hasSuffix(".app")
    }

    static func notificationSinkPath() -> String? {
        if let raw = ProcessInfo.processInfo.environment["SYNAPSE_NOTIFICATION_SINK"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !raw.isEmpty {
            return raw
        }
        return nil
    }

    static func isNotificationIsolationEnabled() -> Bool {
        if notificationSinkPath() != nil { return true }
        let raw = (ProcessInfo.processInfo.environment["SYNAPSE_DISABLE_NOTIFICATIONS"] ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        return raw == "1" || raw == "true" || raw == "yes"
    }

    private static func appendToSink(_ record: [String: Any]) {
        guard let path = notificationSinkPath() else { return }
        let url = URL(fileURLWithPath: path)
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        guard let data = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]),
              var line = String(data: data, encoding: .utf8) else { return }
        line.append("\n")
        if FileManager.default.fileExists(atPath: path),
           let fh = try? FileHandle(forWritingTo: url) {
            fh.seekToEndOfFile()
            fh.write(Data(line.utf8))
            try? fh.close()
        } else {
            try? Data(line.utf8).write(to: url, options: .atomic)
        }
    }

    func setup() {
        guard hasBundle else { return }
        UNUserNotificationCenter.current().delegate = self
    }

    func post(title: String, subtitle: String, body: String, taskId: String?, identifier: String? = nil) -> ActionResultDTO {
        let reqId: String
        if let custom = identifier?.trimmingCharacters(in: .whitespacesAndNewlines), !custom.isEmpty {
            reqId = custom
        } else {
            reqId = "synapse-\(UUID().uuidString)"
        }

        if let backend = testBackend {
            return backend.post(identifier: reqId, title: title, subtitle: subtitle, body: body, taskId: taskId)
        }

        // 测试隔离模式：严禁触碰真实 macOS 通知中心，按需写入隔离 sink
        if Self.isNotificationIsolationEnabled() {
            var rec: [String: Any] = [
                "action": "notify",
                "notificationId": reqId,
                "title": title.isEmpty ? "Agent Synapse" : title,
                "subtitle": subtitle,
                "body": body,
                "ts": Int(Date().timeIntervalSince1970),
            ]
            if let tid = taskId, !tid.isEmpty {
                rec["taskId"] = tid
            }
            Self.appendToSink(rec)
            return ActionResultDTO(
                ok: true,
                action: "notify",
                detail: "isolated_sink",
                app: "AgentSynapse",
                pid: nil,
                path: Self.notificationSinkPath()
            )
        }

        guard hasBundle else {
            return ActionResultDTO(
                ok: false,
                action: "notify",
                detail: "not_in_app_bundle",
                app: "AgentSynapse",
                pid: nil,
                path: nil
            )
        }
        let center = UNUserNotificationCenter.current()
        if center.delegate == nil {
            center.delegate = self
        }

        // 1. 检查或按需请求通知权限
        let authSem = DispatchSemaphore(value: 0)
        var authStatus: UNAuthorizationStatus = .notDetermined
        center.getNotificationSettings { settings in
            authStatus = settings.authorizationStatus
            authSem.signal()
        }
        _ = authSem.wait(timeout: .now() + 3.0)

        if authStatus == .notDetermined {
            let reqSem = DispatchSemaphore(value: 0)
            var granted = false
            center.requestAuthorization(options: [.alert, .sound]) { ok, _ in
                granted = ok
                reqSem.signal()
            }
            let waitRes = reqSem.wait(timeout: .now() + 15.0)
            if waitRes == .timedOut {
                return ActionResultDTO(
                    ok: false,
                    action: "notify",
                    detail: "notification_permission_prompt_timeout",
                    app: "AgentSynapse",
                    pid: nil,
                    path: nil
                )
            }
            if !granted {
                return ActionResultDTO(
                    ok: false,
                    action: "notify",
                    detail: "notification_permission_denied",
                    app: "AgentSynapse",
                    pid: nil,
                    path: nil
                )
            }
        } else if authStatus == .denied {
            return ActionResultDTO(
                ok: false,
                action: "notify",
                detail: "notification_permission_denied",
                app: "AgentSynapse",
                pid: nil,
                path: nil
            )
        }

        // 2. 投递原生系统通知（同 identifier 会原地替换去重，不会堆叠）
        let content = UNMutableNotificationContent()
        content.title = title.isEmpty ? "Agent Synapse" : title
        if !subtitle.isEmpty {
            content.subtitle = subtitle
        }
        content.body = body
        content.sound = .default
        var uinfo: [String: String] = ["notificationId": reqId]
        if let tid = taskId, !tid.isEmpty {
            uinfo["taskId"] = tid
        }
        content.userInfo = uinfo

        let req = UNNotificationRequest(
            identifier: reqId,
            content: content,
            trigger: nil
        )
        let addSem = DispatchSemaphore(value: 0)
        var addError: Error?
        center.add(req) { err in
            addError = err
            addSem.signal()
        }
        let addWait = addSem.wait(timeout: .now() + 3.0)
        if addWait == .timedOut {
            return ActionResultDTO(
                ok: false,
                action: "notify",
                detail: "notification_add_timeout",
                app: "AgentSynapse",
                pid: nil,
                path: nil
            )
        }
        if let err = addError {
            return ActionResultDTO(
                ok: false,
                action: "notify",
                detail: "notification_add_failed:\(err.localizedDescription)",
                app: "AgentSynapse",
                pid: nil,
                path: nil
            )
        }
        return ActionResultDTO(
            ok: true,
            action: "notify",
            detail: "posted",
            app: "AgentSynapse",
            pid: nil,
            path: nil
        )
    }

    /// 仅按精确唯一 ID 撤回该次临时兜底通知，严禁撤回显式 notify、其他任务或其他投递的通知。
    func dismiss(identifier: String) -> ActionResultDTO {
        let trimmed = identifier.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.hasPrefix(Self.fallbackIdPrefix), trimmed.count > Self.fallbackIdPrefix.count else {
            return ActionResultDTO(
                ok: false,
                action: "dismiss-notify",
                detail: "dismiss_requires_fallback_id",
                app: "AgentSynapse",
                pid: nil,
                path: nil
            )
        }
        if let backend = testBackend {
            return backend.dismiss(identifier: trimmed)
        }
        if Self.isNotificationIsolationEnabled() {
            Self.appendToSink([
                "action": "dismiss",
                "notificationId": trimmed,
                "ts": Int(Date().timeIntervalSince1970),
            ])
            return ActionResultDTO(
                ok: true,
                action: "dismiss-notify",
                detail: "isolated_dismissed",
                app: "AgentSynapse",
                pid: nil,
                path: Self.notificationSinkPath()
            )
        }
        guard hasBundle else {
            return ActionResultDTO(
                ok: false,
                action: "dismiss-notify",
                detail: "not_in_app_bundle",
                app: "AgentSynapse",
                pid: nil,
                path: nil
            )
        }
        let center = UNUserNotificationCenter.current()
        center.removePendingNotificationRequests(withIdentifiers: [trimmed])
        center.removeDeliveredNotifications(withIdentifiers: [trimmed])
        return ActionResultDTO(
            ok: true,
            action: "dismiss-notify",
            detail: "dismissed",
            app: "AgentSynapse",
            pid: nil,
            path: nil
        )
    }

    static func selfTestDedupAndTargetedDismiss() -> (Bool, String) {
        final class InMemoryBackend: SynapseNotificationBackend {
            var delivered: [String: (title: String, subtitle: String, body: String, taskId: String?)] = [:]
            var postCalls = 0
            func post(identifier: String, title: String, subtitle: String, body: String, taskId: String?) -> ActionResultDTO {
                postCalls += 1
                delivered[identifier] = (title, subtitle, body, taskId)
                return ActionResultDTO(ok: true, action: "notify", detail: "posted", app: "AgentSynapse", pid: nil, path: nil)
            }
            func dismiss(identifier: String) -> ActionResultDTO {
                delivered.removeValue(forKey: identifier)
                return ActionResultDTO(ok: true, action: "dismiss-notify", detail: "dismissed", app: "AgentSynapse", pid: nil, path: nil)
            }
        }
        let nc = SynapseNotificationCenter()
        let mem = InMemoryBackend()
        nc.testBackend = mem
        let fb1 = "synapse-fallback-taskA-att1"
        let fb1OtherAttempt = "synapse-fallback-taskA-att2"
        let fbOtherTask = "synapse-fallback-taskB-att1"
        let explicitId = "synapse-explicit-taskA-exp1"

        // 1) 同任务同一次投递重复兜底 -> 按唯一 ID 原地去重为 1 条
        _ = nc.post(title: "T", subtitle: "agy -> codex", body: "first", taskId: "taskA", identifier: fb1)
        _ = nc.post(title: "T", subtitle: "agy -> codex", body: "second", taskId: "taskA", identifier: fb1)
        guard mem.postCalls == 2, mem.delivered.count == 1, mem.delivered[fb1]?.body == "second" else {
            return (false, "dedup_failed")
        }
        // 2) 同任务另一次投递、其他任务、显式 notify 各自独立
        _ = nc.post(title: "T", subtitle: "s", body: "other-att", taskId: "taskA", identifier: fb1OtherAttempt)
        _ = nc.post(title: "T", subtitle: "s", body: "other-task", taskId: "taskB", identifier: fbOtherTask)
        _ = nc.post(title: "T", subtitle: "s", body: "explicit", taskId: "taskA", identifier: explicitId)
        guard mem.delivered.count == 4 else { return (false, "distinct_count_failed") }

        // 3) 拒绝撤回显式通知 ID
        let badDismiss = nc.dismiss(identifier: explicitId)
        guard !badDismiss.ok, badDismiss.detail == "dismiss_requires_fallback_id", mem.delivered[explicitId] != nil else {
            return (false, "explicit_dismiss_must_be_blocked")
        }
        // 4) 定向撤回 fb1 后仅移除 fb1，其余 3 条完好保留
        let okDismiss = nc.dismiss(identifier: fb1)
        guard okDismiss.ok,
              mem.delivered[fb1] == nil,
              mem.delivered[fb1OtherAttempt] != nil,
              mem.delivered[fbOtherTask] != nil,
              mem.delivered[explicitId] != nil else {
            return (false, "targeted_dismiss_collateral_damage")
        }
        return (true, "ok")
    }

    // 即使 AgentSynapse.app 在前台，也强制弹出横幅并播放提示音
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    // 点击通知横幅：跳转到对应任务会话或任务监控页
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let tid = response.notification.request.content.userInfo["taskId"] as? String
        DispatchQueue.main.async { [weak self] in
            self?.onOpenTask?(tid)
        }
        completionHandler()
    }
}

// MARK: - 菜单栏模板图标（严格正三角：上方居中 1 节点，下方左右 2 节点，底边水平；与 App 图标和画布动画同向）

enum SynapseMenuBarIcon {
    static func makeTemplateImage(ready: Bool) -> NSImage {
        if !ready, let warn = NSImage(systemSymbolName: "exclamationmark.triangle", accessibilityDescription: "Agent Synapse") {
            warn.isTemplate = true
            return warn
        }
        let size = NSSize(width: 18, height: 18)
        let img = NSImage(size: size, flipped: false) { _ in
            // AppKit flipped=false: y=0 在底部，y=18 在顶部
            // 正三角形三顶点：上方居中 1 个节点，下方左右 2 个节点（底边水平）
            let top = NSPoint(x: 9.0, y: 13.6)
            let bottomLeft = NSPoint(x: 4.1, y: 4.8)
            let bottomRight = NSPoint(x: 13.9, y: 4.8)
            let nodeRadius: CGFloat = 2.15
            let ringStroke: CGFloat = 1.45
            let edgeStroke: CGFloat = 1.25

            NSColor.black.setStroke()

            // 三条连线（从各节点环外缘相连，避免穿过空心节点内部）
            func drawEdge(from a: NSPoint, to b: NSPoint) {
                let dx = b.x - a.x
                let dy = b.y - a.y
                let dist = hypot(dx, dy)
                guard dist > nodeRadius * 2.2 else { return }
                let ux = dx / dist
                let uy = dy / dist
                let start = NSPoint(x: a.x + ux * (nodeRadius + 0.35), y: a.y + uy * (nodeRadius + 0.35))
                let end = NSPoint(x: b.x - ux * (nodeRadius + 0.35), y: b.y - uy * (nodeRadius + 0.35))
                let line = NSBezierPath()
                line.lineWidth = edgeStroke
                line.lineCapStyle = .round
                line.move(to: start)
                line.line(to: end)
                line.stroke()
            }

            drawEdge(from: top, to: bottomLeft)
            drawEdge(from: top, to: bottomRight)
            drawEdge(from: bottomLeft, to: bottomRight)

            // 三个空心圆环节点（Retina 清晰、模板着色自适应明暗菜单栏）
            for center in [top, bottomLeft, bottomRight] {
                let rect = NSRect(
                    x: center.x - nodeRadius,
                    y: center.y - nodeRadius,
                    width: nodeRadius * 2,
                    height: nodeRadius * 2
                )
                let ring = NSBezierPath(ovalIn: rect)
                ring.lineWidth = ringStroke
                ring.stroke()
            }
            return true
        }
        img.isTemplate = true
        img.accessibilityDescription = "Agent Synapse"
        return img
    }
}

// MARK: - 菜单栏常驻与守护进程入口（含标准 macOS 窗口/视图/编辑菜单）

final class SynapseAppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let startHidden: Bool
    private var isMenuOpen = false
    private var lastHiddenAt: Date?
    private var suppressBecomeActiveUntil: Date?
    private var statusItem: NSStatusItem!
    private let menu = NSMenu()
    private let console = MainConsoleWindowController()
    private var guiServer: GUIServer?
    private var timer: Timer?
    private let recoveryQueue = DispatchQueue(label: "local.agent-synapse.recovery", qos: .utility)
    private let recoveryLock = NSLock()
    private var recoveryInFlight = false
    private var lastRecoveryAttempt: TimeInterval = 0
    private var recoveryInterval: TimeInterval {
        if let raw = ProcessInfo.processInfo.environment["SYNAPSE_RECOVERY_INTERVAL"],
           let v = Double(raw), v >= 0.2 {
            return v
        }
        return 15.0
    }

    private func triggerBackgroundRecovery(source: String) {
        if ProcessInfo.processInfo.environment["SYNAPSE_DISABLE_AUTO_RECOVERY"] == "1" {
            return
        }
        guard let cli = SynapseConfigStore.resolveSynapseCLIPath() else { return }
        recoveryLock.lock()
        if recoveryInFlight {
            recoveryLock.unlock()
            return
        }
        recoveryInFlight = true
        lastRecoveryAttempt = Date().timeIntervalSince1970
        recoveryLock.unlock()

        recoveryQueue.async { [weak self] in
            defer {
                self?.recoveryLock.lock()
                self?.recoveryInFlight = false
                self?.recoveryLock.unlock()
            }
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: cli)
            proc.arguments = ["_recover", "--source", source]
            proc.environment = ProcessInfo.processInfo.environment
            proc.standardInput = FileHandle.nullDevice
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
            do {
                try proc.run()
                proc.waitUntilExit()
            } catch {}
            DispatchQueue.main.async {
                self?.refreshStatusButton()
                if self?.console.isWindowVisible == true {
                    self?.console.refreshAll(forceTasksRedraw: true)
                }
            }
        }
    }

    init(startHidden: Bool = false) {
        self.startHidden = startHidden
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        menu.delegate = self
        statusItem.menu = menu
        refreshStatusButton()

        let server = GUIServer { args in
            CommandDispatcher.execute(args)
        }
        _ = server.start()
        guiServer = server

        SynapseNotificationCenter.shared.setup()
        SynapseNotificationCenter.shared.onOpenTask = { [weak self] taskId in
            guard let self else { return }
            if let tid = taskId, !tid.isEmpty, !tid.hasPrefix("send-") {
                let tasks = DispatchTaskSummary.loadRecentFast(limit: Int.max)
                if let hit = tasks.first(where: { $0.task == tid || $0.task.hasPrefix(tid) }) {
                    // 点击系统通知直达目标会话：压制 macOS 激活本 App 时自动弹主窗口，并主动让出前台避免遮挡目标 App
                    self.suppressBecomeActiveUntil = Date().addingTimeInterval(2.5)
                    self.lastHiddenAt = Date()
                    self.console.hideForJump()
                    NSApp.hide(nil)
                    DispatchQueue.global(qos: .userInitiated).async {
                        var resolvedHit = hit
                        if (resolvedHit.sessionTitle ?? "").isEmpty && !resolvedHit.targetSession.isEmpty {
                            let fullTitle = DispatchTaskSummary.resolveParticipantDisplayTitle(agent: resolvedHit.targetAgent, sessionId: resolvedHit.targetSession)
                            if !fullTitle.hasPrefix(DispatchTaskSummary.agentDisplayName(resolvedHit.targetAgent) + " (") {
                                resolvedHit.sessionTitle = fullTitle
                            }
                        }
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                            self.console.performTaskJump(resolvedHit)
                        }
                    }
                    return
                }
            }
            self.console.show(tab: .tasks)
        }

        console.onWindowClosed = { [weak self] in
            self?.lastHiddenAt = Date()
            self?.refreshStatusButton()
        }
        console.onLanguageChanged = { [weak self] in
            self?.setupMainMenu()
            self?.refreshStatusButton()
        }

        // 始终保持 .regular 策略：程序坞保留运行小白点、点击程序坞图标随时呼出窗口；
        // 仅在 --background 启动时不主动弹窗抢焦点；隔离测试可设 SYNAPSE_HEADLESS_DAEMON=1 静默运行
        if ProcessInfo.processInfo.environment["SYNAPSE_HEADLESS_DAEMON"] == "1" {
            NSApp.setActivationPolicy(.prohibited)
        } else {
            NSApp.setActivationPolicy(.regular)
        }
        if !startHidden {
            console.show()
        }

        // 登录自启 / App 重启 / 后台服务重启路径自动执行一次幂等恢复扫描（严禁重放 prompt 或盲发未知态通知）
        triggerBackgroundRecovery(source: startHidden ? "app_background_launch" : "app_launch")

        // 后台懒执行历史积压清理（默认保留 14 天 / 最多 200 条终态记录，每 6 小时最多扫一次，不碰运行中任务）
        DispatchQueue.global(qos: .background).async {
            SynapseConfigStore.pruneIfDue()
        }

        let tickSec = min(3.0, recoveryInterval)
        timer = Timer.scheduledTimer(withTimeInterval: tickSec, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.refreshStatusButton()
            if self.console.isWindowVisible {
                self.console.refreshAll()
            }
            let now = Date().timeIntervalSince1970
            if now - self.lastRecoveryAttempt >= self.recoveryInterval {
                DispatchQueue.global(qos: .utility).async { [weak self] in
                    guard let self else { return }
                    if DispatchTaskSummary.hasRecoverableOrWaitingTasks() {
                        self.triggerBackgroundRecovery(source: "app_timer")
                    }
                }
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        guiServer?.stop()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if let until = suppressBecomeActiveUntil, Date() < until {
            return false
        }
        // 点击程序坞图标 / Spotlight 再次打开时，无论是否后台启动，一律立刻呼出主窗口
        console.show()
        return true
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        guard !isMenuOpen else { return }
        if let until = suppressBecomeActiveUntil, Date() < until {
            return
        }
        if let hidAt = lastHiddenAt, Date().timeIntervalSince(hidAt) < 0.6 {
            return
        }
        if !console.isWindowVisible {
            console.show()
        }
    }

    func menuWillOpen(_ menu: NSMenu) {
        isMenuOpen = true
    }

    func menuDidClose(_ menu: NSMenu) {
        isMenuOpen = false
    }

    static func applyStatusButtonAppearance(_ button: NSButton, permsReady: Bool) {
        button.attributedTitle = NSAttributedString(string: "")
        button.title = ""
        button.image = SynapseMenuBarIcon.makeTemplateImage(ready: permsReady)
        button.imagePosition = .imageOnly
    }

    private func refreshStatusButton() {
        guard let button = statusItem.button else { return }
        let perms = Permissions.check(prompt: false)
        Self.applyStatusButtonAppearance(button, permsReady: perms.ready)
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let perms = Permissions.check(prompt: false)

        let headTitle = perms.ready
            ? L10n.t("Agent Synapse · 权限已就绪", "Agent Synapse · Ready")
            : L10n.t("Agent Synapse · 尚缺系统权限", "Agent Synapse · Permissions Needed")
        let header = NSMenuItem(title: headTitle, action: nil, keyEquivalent: "")
        header.isEnabled = false
        menu.addItem(header)

        let openRouting = NSMenuItem(title: L10n.t("打开控制台 · 神经突触与路由…", "Open Console · Synapse & Routing…"), action: #selector(handleOpenRouting), keyEquivalent: ",")
        openRouting.target = self
        menu.addItem(openRouting)

        let openTasks = NSMenuItem(title: L10n.t("打开控制台 · 任务监控台…", "Open Console · Task Monitor…"), action: #selector(handleOpenTasks), keyEquivalent: "")
        openTasks.target = self
        menu.addItem(openTasks)

        let openPerms = NSMenuItem(title: L10n.t("打开控制台 · 权限与守护…", "Open Console · Permissions…"), action: #selector(handleOpenPerms), keyEquivalent: "")
        openPerms.target = self
        menu.addItem(openPerms)

        menu.addItem(.separator())

        let tasks = DispatchTaskSummary.loadRecentFast(limit: 6)
        // 若存在未富化标题的近期任务，后台异步预热缓存供下次弹出即显，绝不阻塞菜单栏主线程
        if tasks.contains(where: { ($0.sessionTitle ?? "").isEmpty && !$0.targetSession.isEmpty }) {
            DispatchQueue.global(qos: .utility).async {
                _ = DispatchTaskSummary.loadRecent(limit: 20)
            }
        }
        if tasks.isEmpty {
            let empty = NSMenuItem(title: L10n.t("暂无近期跨 Agent 派单记录", "No recent dispatches"), action: nil, keyEquivalent: "")
            empty.isEnabled = false
            menu.addItem(empty)
        } else {
            let titleItem = NSMenuItem(title: L10n.t("快捷跳转近期任务", "Jump to Recent Task"), action: nil, keyEquivalent: "")
            titleItem.isEnabled = false
            menu.addItem(titleItem)
            for t in tasks {
                let prefix = t.isActive ? "● " : "○ "
                let sessTag = " [\(t.displayTargetSessionTitle)]"
                let label = "\(prefix)\(t.callerAgent) → \(t.targetAgent)\(sessTag) · \(t.statusLabel)"
                let item = NSMenuItem(title: label, action: #selector(handleFocusTask(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = t
                menu.addItem(item)
            }
        }

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: L10n.t("退出 Agent Synapse", "Quit Agent Synapse"), action: #selector(handleQuit), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)
    }

    @objc private func handleOpenRouting() { console.show(tab: .routing) }
    @objc private func handleOpenTasks() { console.show(tab: .tasks) }
    @objc private func handleOpenPerms() { console.show(tab: .permissions) }

    @objc private func handleFocusTask(_ sender: NSMenuItem) {
        if let task = sender.representedObject as? DispatchTaskSummary {
            console.performTaskJump(task)
        }
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: L10n.t("收起到菜单栏", "Hide to Menu Bar"), action: #selector(handleHideMainWindow), keyEquivalent: "w")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: L10n.t("退出 Agent Synapse", "Quit Agent Synapse"), action: #selector(handleQuit), keyEquivalent: "q")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: L10n.t("编辑", "Edit"))
        editMenu.addItem(withTitle: L10n.t("剪切", "Cut"), action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: L10n.t("拷贝", "Copy"), action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: L10n.t("粘贴", "Paste"), action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: L10n.t("全选", "Select All"), action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        let viewMenuItem = NSMenuItem()
        let viewMenu = NSMenu(title: L10n.t("显示", "View"))
        let fsItem = NSMenuItem(title: L10n.t("进入/退出全屏幕", "Toggle Full Screen"), action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        fsItem.keyEquivalentModifierMask = [.command, .control]
        viewMenu.addItem(fsItem)
        viewMenuItem.submenu = viewMenu
        mainMenu.addItem(viewMenuItem)

        let windowMenuItem = NSMenuItem()
        let windowMenu = NSMenu(title: L10n.t("窗口", "Window"))
        windowMenu.addItem(withTitle: L10n.t("最小化", "Minimize"), action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: L10n.t("缩放", "Zoom"), action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        windowMenuItem.submenu = windowMenu
        mainMenu.addItem(windowMenuItem)

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = windowMenu
    }

    @objc private func handleHideMainWindow() {
        console.hideToMenuBar()
    }

    @objc private func handleQuit() {
        NSApp.terminate(nil)
    }
}

enum SynapseMenuBarApp {
    private static var retainedDelegate: SynapseAppDelegate?

    static func run(startHidden: Bool = false) -> Never {
        let app = NSApplication.shared
        let delegate = SynapseAppDelegate(startHidden: startHidden)
        retainedDelegate = delegate
        app.delegate = delegate
        app.run()
        exit(0)
    }
}
