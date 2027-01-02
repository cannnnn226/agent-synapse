import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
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

private final class ClickableCardView: NSView {
    var onClick: (() -> Void)?
    override func mouseDown(with event: NSEvent) {
        onClick?()
        super.mouseDown(with: event)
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
    private let badgeLabel = NSTextField(labelWithString: "")
    private let warningIcon = NSImageView()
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

        badgeLabel.translatesAutoresizingMaskIntoConstraints = false
        badgeLabel.font = .monospacedDigitSystemFont(ofSize: 10.5, weight: .semibold)
        badgeLabel.textColor = NSColor(calibratedRed: 0.30, green: 0.82, blue: 0.98, alpha: 1)
        badgeLabel.isHidden = true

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
        addSubview(badgeLabel)
        addSubview(warningIcon)

        NSLayoutConstraint.activate([
            heightAnchor.constraint(equalToConstant: 34),
            iconView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            iconView.centerYAnchor.constraint(equalTo: centerYAnchor),
            iconView.widthAnchor.constraint(equalToConstant: 17),
            iconView.heightAnchor.constraint(equalToConstant: 17),

            titleLabel.leadingAnchor.constraint(equalTo: iconView.trailingAnchor, constant: 9),
            titleLabel.centerYAnchor.constraint(equalTo: centerYAnchor),
            titleLabel.trailingAnchor.constraint(lessThanOrEqualTo: badgeLabel.leadingAnchor, constant: -6),

            badgeLabel.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            badgeLabel.centerYAnchor.constraint(equalTo: centerYAnchor),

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

    func setBadge(_ text: String?) {
        if let text, !text.isEmpty {
            badgeLabel.stringValue = text
            badgeLabel.isHidden = false
            warningIcon.isHidden = true
        } else {
            badgeLabel.isHidden = true
        }
    }

    func setNeedsAttention(_ needed: Bool) {
        warningIcon.isHidden = !needed
        if needed { badgeLabel.isHidden = true }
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
    private var disableAgentButton: NSButton?
    private var disabledStripContainer: NSView?
    private var disabledStripStack: NSStackView?
    private var disabledStripHeightConstraint: NSLayoutConstraint?
    private var disabledStripTopConstraint: NSLayoutConstraint?

    // Tab 2: 任务监控台（支持活跃/已归档双视图 + 4 种分组折叠 + 二次确认归档/清空）
    private var taskScopeControl: NSSegmentedControl?
    private var showArchivedTasks = false
    private var taskSummaryLabel: NSTextField?
    private var taskGroupCaption: NSTextField?
    private var taskGroupPopup: NSPopUpButton?
    private var taskSearchField: NSSearchField?
    /// 任务搜索关键词（「活跃」「已归档」两个页签共用，切页签后继续生效）
    private var taskSearchQuery: String = ""
    private var taskClearButton: NSButton?
    private var openDirButton: NSButton?
    private var taskRefreshButton: NSButton?
    private var taskStackView: NSStackView?
    private var recentTasksCache: [DispatchTaskSummary] = []
    private var displayedTasksCache: [DispatchTaskSummary] = []
    private var lastRenderedTasksFingerprint: String = ""
    private var isRefreshingTasks = false
    /// 用户手动展开(true)/收起(false)的会话组，持久化到 UserDefaults；活跃与归档视图各自记忆。
    /// 没有记录的组走默认：仅「活跃」视图的第一个组展开，「归档」视图全部收起。
    private static let groupExpandDefaultsKey = "taskGroupExpandState"
    private var groupExpandState: [String: Bool] = (UserDefaults.standard.dictionary(forKey: MainConsoleWindowController.groupExpandDefaultsKey) as? [String: Bool]) ?? [:]
    private func groupStateKey(_ key: String) -> String { (showArchivedTasks ? "arch|" : "act|") + key }
    private func setGroupExpanded(_ key: String, _ expanded: Bool) {
        groupExpandState[groupStateKey(key)] = expanded
        // 控制体积：只保留最近 500 条记录
        if groupExpandState.count > 500 {
            for k in groupExpandState.keys.prefix(groupExpandState.count - 500) { groupExpandState.removeValue(forKey: k) }
        }
        UserDefaults.standard.set(groupExpandState, forKey: MainConsoleWindowController.groupExpandDefaultsKey)
    }

    // Tab 3: 权限与守护诊断
    private var axTitleLabel: NSTextField?
    private var axSubLabel: NSTextField?
    private var axStatusLabel: NSTextField?
    private var axGrantButton: NSButton?
    private var scTitleLabel: NSTextField?
    private var scSubLabel: NSTextField?
    private var scStatusLabel: NSTextField?
    private var scGrantButton: NSButton?
    private var hostIntTitleLabel: NSTextField?
    private var hostIntSubLabel: NSTextField?
    private var hostIntButton: NSButton?
    private var isRefreshingHostInt = false
    private var lastHostIntCheck: TimeInterval = 0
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

    private func bringToFront(centerWindow: Bool) {
        NSApp.activate(ignoringOtherApps: true)
        if centerWindow {
            window?.center()
        }
        window?.orderFrontRegardless()
        window?.makeKeyAndOrderFront(nil)
    }

    /// 离线多尺寸多语言渲染（用于视觉验收常规尺寸、拉宽/全屏尺寸与中英文）
    static func renderSnapshots(outDir: String) -> Bool {
        try? FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)

        let ctrl = MainConsoleWindowController()
        ctrl.buildWindow()
        guard let win = ctrl.window, let root = win.contentView else { return false }

        let oldLang = SynapseConfigStore.currentLanguageSetting()
        defer { SynapseConfigStore.setLanguage(oldLang) }

        let cases: [(name: String, lang: String, tab: ConsoleTab, size: NSSize)] = [
            ("console-zh-normal.png", "zh", .routing, NSSize(width: 920, height: 690)),
            ("console-en-wide.png", "en", .routing, NSSize(width: 1220, height: 780)),
            ("console-zh-tasks.png", "zh", .tasks, NSSize(width: 920, height: 690)),
            ("console-zh-permissions.png", "zh", .permissions, NSSize(width: 920, height: 690)),
        ]
        let nowTs = Int(Date().timeIntervalSince1970)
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
                resultFilePath: nil
            ),
        ]
        for item in cases {
            win.setContentSize(item.size)
            SynapseConfigStore.setLanguage(item.lang)
            ctrl.selectTab(item.tab)
            ctrl.applyLocalization()
            ctrl.refreshAll()
            if item.tab == .tasks {
                ctrl.recentTasksCache = demoTasks
                ctrl.refreshTasksTab(tasks: demoTasks, force: true)
            }
            ctrl.synapseCanvas?.triggerBurst(agentId: "agy")
            root.layoutSubtreeIfNeeded()

            let bounds = root.bounds
            guard let rep = root.bitmapImageRepForCachingDisplay(in: bounds) else { continue }
            root.cacheDisplay(in: bounds, to: rep)
            if let png = rep.representation(using: .png, properties: [:]) {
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
        DispatchTaskSummary.invalidateSessionMetaCache()
        lastTransientHint = nil
        permHintLabel?.stringValue = ""
        lastHostIntCheck = 0
        applyLocalization()
        refreshAll(forceTasksRedraw: true)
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
        appRow.addSubview(acpField)
        appRow.addSubview(infoLbl)
        NSLayoutConstraint.activate([
            appRow.heightAnchor.constraint(equalToConstant: 30),
            appCap.leadingAnchor.constraint(equalTo: appRow.leadingAnchor),
            appCap.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
            appPopup.trailingAnchor.constraint(equalTo: appRow.trailingAnchor),
            appPopup.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
            appPopup.widthAnchor.constraint(equalToConstant: 230),
            acpField.trailingAnchor.constraint(equalTo: appRow.trailingAnchor),
            acpField.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
            acpField.widthAnchor.constraint(equalToConstant: 310),
            infoLbl.trailingAnchor.constraint(equalTo: appRow.trailingAnchor),
            infoLbl.leadingAnchor.constraint(greaterThanOrEqualTo: appCap.trailingAnchor, constant: 12),
            infoLbl.centerYAnchor.constraint(equalTo: appRow.centerYAnchor),
        ])

        for sub in [badge, iTitle, iSub, savedHint, disableBtn, rowDivider, modeCap, modeSeg, appRow] {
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

            savedHint.trailingAnchor.constraint(equalTo: disableBtn.leadingAnchor, constant: -10),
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

    // MARK: - Tab 2: 任务监控台（支持按目标会话 / 源会话 / 状态 / 时间平铺分组与折叠）

    private func buildTasksTab() -> NSView {
        let container = NSView()

        let topBar = NSView()
        topBar.translatesAutoresizingMaskIntoConstraints = false

        let scopeSeg = NSSegmentedControl(labels: ["", ""], trackingMode: .selectOne, target: self, action: #selector(handleTaskScopeChanged(_:)))
        scopeSeg.translatesAutoresizingMaskIntoConstraints = false
        scopeSeg.segmentStyle = .rounded
        scopeSeg.selectedSegment = 0
        scopeSeg.selectedSegmentBezelColor = modeControlBezel("app")
        taskScopeControl = scopeSeg

        let groupCap = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.62))
        taskGroupCaption = groupCap

        let groupPop = NSPopUpButton(frame: .zero, pullsDown: false)
        groupPop.translatesAutoresizingMaskIntoConstraints = false
        groupPop.target = self
        groupPop.action = #selector(handleTaskGroupChanged(_:))
        taskGroupPopup = groupPop

        let clearBtn = NSButton(title: "", target: self, action: #selector(handleTaskBulkArchiveOrPurge))
        clearBtn.translatesAutoresizingMaskIntoConstraints = false
        clearBtn.bezelStyle = .rounded
        taskClearButton = clearBtn

        let openDirBtn = NSButton(title: "", target: self, action: #selector(handleOpenDispatchesDir))
        openDirBtn.translatesAutoresizingMaskIntoConstraints = false
        openDirBtn.bezelStyle = .rounded
        openDirButton = openDirBtn

        let refreshBtn = NSButton(title: "", target: self, action: #selector(handleManualRefresh))
        refreshBtn.translatesAutoresizingMaskIntoConstraints = false
        refreshBtn.bezelStyle = .rounded
        taskRefreshButton = refreshBtn

        for sub in [scopeSeg, groupCap, groupPop, clearBtn, openDirBtn, refreshBtn] { topBar.addSubview(sub) }

        let summary = makeLabel("", size: 11.5, weight: .medium, color: NSColor.white.withAlphaComponent(0.68))
        summary.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        taskSummaryLabel = summary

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
        search.placeholderString = L10n.t("搜索会话 / 派单 / Agent", "Search sessions / dispatches / agents")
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

        container.addSubview(topBar)
        container.addSubview(summary)
        container.addSubview(searchBox)
        container.addSubview(scroll)

        NSLayoutConstraint.activate([
            topBar.topAnchor.constraint(equalTo: container.topAnchor),
            topBar.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            topBar.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            topBar.heightAnchor.constraint(equalToConstant: 30),

            scopeSeg.leadingAnchor.constraint(equalTo: topBar.leadingAnchor),
            scopeSeg.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            refreshBtn.trailingAnchor.constraint(equalTo: topBar.trailingAnchor),
            refreshBtn.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            openDirBtn.trailingAnchor.constraint(equalTo: refreshBtn.leadingAnchor, constant: -6),
            openDirBtn.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            clearBtn.trailingAnchor.constraint(equalTo: openDirBtn.leadingAnchor, constant: -6),
            clearBtn.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            groupPop.trailingAnchor.constraint(equalTo: clearBtn.leadingAnchor, constant: -8),
            groupPop.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),
            groupPop.widthAnchor.constraint(greaterThanOrEqualToConstant: 108),

            groupCap.trailingAnchor.constraint(equalTo: groupPop.leadingAnchor, constant: -6),
            groupCap.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),

            summary.topAnchor.constraint(equalTo: topBar.bottomAnchor, constant: 9),
            summary.leadingAnchor.constraint(equalTo: container.leadingAnchor, constant: 2),
            summary.trailingAnchor.constraint(lessThanOrEqualTo: searchBox.leadingAnchor, constant: -10),

            searchBox.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            searchBox.centerYAnchor.constraint(equalTo: summary.centerYAnchor),
            searchBox.widthAnchor.constraint(equalToConstant: 230),
            searchBox.heightAnchor.constraint(equalToConstant: 26),

            scroll.topAnchor.constraint(equalTo: searchBox.bottomAnchor, constant: 8),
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

    // MARK: - Tab 3: 权限与守护诊断（响应式卡片布局）

    private func buildPermissionsTab() -> NSView {
        let container = NSView()

        // 1. 辅助功能卡片
        let axCard = makeCard()
        let axTitle = makeLabel("", size: 14, weight: .semibold)
        axTitleLabel = axTitle
        let axSub = makeLabel("", size: 11.5, color: NSColor.white.withAlphaComponent(0.58))
        axSubLabel = axSub
        let axSt = makeLabel("", size: 12.5, weight: .bold)
        axSt.alignment = .right
        axStatusLabel = axSt
        let axBtn = NSButton(title: "", target: self, action: #selector(openAccessibility))
        axBtn.translatesAutoresizingMaskIntoConstraints = false
        axBtn.bezelStyle = .rounded
        axGrantButton = axBtn
        for sub in [axTitle, axSub, axSt, axBtn] { axCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            axCard.heightAnchor.constraint(equalToConstant: 64),
            axTitle.topAnchor.constraint(equalTo: axCard.topAnchor, constant: 11),
            axTitle.leadingAnchor.constraint(equalTo: axCard.leadingAnchor, constant: 16),
            axSub.topAnchor.constraint(equalTo: axTitle.bottomAnchor, constant: 4),
            axSub.leadingAnchor.constraint(equalTo: axTitle.leadingAnchor),
            axSub.trailingAnchor.constraint(lessThanOrEqualTo: axSt.leadingAnchor, constant: -12),
            axBtn.trailingAnchor.constraint(equalTo: axCard.trailingAnchor, constant: -16),
            axBtn.centerYAnchor.constraint(equalTo: axCard.centerYAnchor),
            axBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 88),
            axSt.trailingAnchor.constraint(equalTo: axBtn.leadingAnchor, constant: -14),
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
        scStatusLabel = scSt
        let scBtn = NSButton(title: "", target: self, action: #selector(openScreenRecording))
        scBtn.translatesAutoresizingMaskIntoConstraints = false
        scBtn.bezelStyle = .rounded
        scGrantButton = scBtn
        for sub in [scTitle, scSub, scSt, scBtn] { scCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            scCard.heightAnchor.constraint(equalToConstant: 64),
            scTitle.topAnchor.constraint(equalTo: scCard.topAnchor, constant: 11),
            scTitle.leadingAnchor.constraint(equalTo: scCard.leadingAnchor, constant: 16),
            scSub.topAnchor.constraint(equalTo: scTitle.bottomAnchor, constant: 4),
            scSub.leadingAnchor.constraint(equalTo: scTitle.leadingAnchor),
            scSub.trailingAnchor.constraint(lessThanOrEqualTo: scSt.leadingAnchor, constant: -12),
            scBtn.trailingAnchor.constraint(equalTo: scCard.trailingAnchor, constant: -16),
            scBtn.centerYAnchor.constraint(equalTo: scCard.centerYAnchor),
            scBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 88),
            scSt.trailingAnchor.constraint(equalTo: scBtn.leadingAnchor, constant: -14),
            scSt.centerYAnchor.constraint(equalTo: scCard.centerYAnchor),
        ])

        // 3. 宿主一键接入卡片（MCP + 独立 Skill，零手动桥接）
        let hostCard = makeCard()
        let hTitle = makeLabel("", size: 13.5, weight: .semibold)
        hostIntTitleLabel = hTitle
        let hSub = makeLabel("", size: 11.2, color: NSColor.white.withAlphaComponent(0.62))
        hSub.usesSingleLineMode = false
        hSub.maximumNumberOfLines = 2
        hSub.lineBreakMode = .byWordWrapping
        hostIntSubLabel = hSub
        let hBtn = NSButton(title: "", target: self, action: #selector(handleIntegrateHosts))
        hBtn.translatesAutoresizingMaskIntoConstraints = false
        hBtn.bezelStyle = .rounded
        hBtn.bezelColor = modeControlBezel("app")
        hBtn.contentTintColor = .white
        hostIntButton = hBtn
        for sub in [hTitle, hSub, hBtn] { hostCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            hostCard.heightAnchor.constraint(equalToConstant: 78),
            hTitle.topAnchor.constraint(equalTo: hostCard.topAnchor, constant: 11),
            hTitle.leadingAnchor.constraint(equalTo: hostCard.leadingAnchor, constant: 16),
            hTitle.trailingAnchor.constraint(lessThanOrEqualTo: hBtn.leadingAnchor, constant: -12),
            hSub.topAnchor.constraint(equalTo: hTitle.bottomAnchor, constant: 4),
            hSub.leadingAnchor.constraint(equalTo: hTitle.leadingAnchor),
            hSub.trailingAnchor.constraint(lessThanOrEqualTo: hBtn.leadingAnchor, constant: -12),
            hBtn.trailingAnchor.constraint(equalTo: hostCard.trailingAnchor, constant: -16),
            hBtn.centerYAnchor.constraint(equalTo: hostCard.centerYAnchor),
            hBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 110),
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

        // 5. 排障提示区（拉伸窗口时自动扩展）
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
        permHintLabel = feedback
        for sub in [tipTitle, tipBody, feedback] { tipCard.addSubview(sub) }
        NSLayoutConstraint.activate([
            tipCard.heightAnchor.constraint(greaterThanOrEqualToConstant: 110),
            tipTitle.topAnchor.constraint(equalTo: tipCard.topAnchor, constant: 12),
            tipTitle.leadingAnchor.constraint(equalTo: tipCard.leadingAnchor, constant: 16),
            tipTitle.trailingAnchor.constraint(equalTo: tipCard.trailingAnchor, constant: -16),
            tipBody.topAnchor.constraint(equalTo: tipTitle.bottomAnchor, constant: 6),
            tipBody.leadingAnchor.constraint(equalTo: tipTitle.leadingAnchor),
            tipBody.trailingAnchor.constraint(equalTo: tipTitle.trailingAnchor),
            feedback.leadingAnchor.constraint(equalTo: tipTitle.leadingAnchor),
            feedback.trailingAnchor.constraint(equalTo: tipTitle.trailingAnchor),
            feedback.bottomAnchor.constraint(equalTo: tipCard.bottomAnchor, constant: -10),
        ])

        // 5. 底部操作条
        let footer = NSView()
        footer.translatesAutoresizingMaskIntoConstraints = false
        let resetBtn = NSButton(title: "", target: self, action: #selector(handleResetStaleTCC))
        resetBtn.translatesAutoresizingMaskIntoConstraints = false
        resetBtn.bezelStyle = .rounded
        resetTCCButton = resetBtn

        let revealBtn = NSButton(title: "", target: self, action: #selector(handleRevealApp))
        revealBtn.translatesAutoresizingMaskIntoConstraints = false
        revealBtn.bezelStyle = .rounded
        revealAppButton = revealBtn

        let refreshBtn = NSButton(title: "", target: self, action: #selector(handleManualRefresh))
        refreshBtn.translatesAutoresizingMaskIntoConstraints = false
        refreshBtn.bezelStyle = .rounded
        permRefreshButton = refreshBtn

        let relaunchBtn = NSButton(title: "", target: self, action: #selector(handleRelaunch))
        relaunchBtn.translatesAutoresizingMaskIntoConstraints = false
        relaunchBtn.bezelStyle = .rounded
        relaunchBtn.keyEquivalent = "\r"
        relaunchButton = relaunchBtn

        for sub in [resetBtn, revealBtn, refreshBtn, relaunchBtn] { footer.addSubview(sub) }
        NSLayoutConstraint.activate([
            footer.heightAnchor.constraint(equalToConstant: 32),
            resetBtn.leadingAnchor.constraint(equalTo: footer.leadingAnchor),
            resetBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
            revealBtn.leadingAnchor.constraint(equalTo: resetBtn.trailingAnchor, constant: 10),
            revealBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
            relaunchBtn.trailingAnchor.constraint(equalTo: footer.trailingAnchor),
            relaunchBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
            relaunchBtn.widthAnchor.constraint(greaterThanOrEqualToConstant: 100),
            refreshBtn.trailingAnchor.constraint(equalTo: relaunchBtn.leadingAnchor, constant: -10),
            refreshBtn.centerYAnchor.constraint(equalTo: footer.centerYAnchor),
        ])

        for sub in [axCard, scCard, hostCard, daemonCard, tipCard, footer] { container.addSubview(sub) }
        NSLayoutConstraint.activate([
            axCard.topAnchor.constraint(equalTo: container.topAnchor),
            axCard.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            axCard.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            scCard.topAnchor.constraint(equalTo: axCard.bottomAnchor, constant: 9),
            scCard.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            scCard.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            hostCard.topAnchor.constraint(equalTo: scCard.bottomAnchor, constant: 9),
            hostCard.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            hostCard.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            daemonCard.topAnchor.constraint(equalTo: hostCard.bottomAnchor, constant: 9),
            daemonCard.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            daemonCard.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            tipCard.topAnchor.constraint(equalTo: daemonCard.bottomAnchor, constant: 9),
            tipCard.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            tipCard.trailingAnchor.constraint(equalTo: container.trailingAnchor),

            footer.topAnchor.constraint(equalTo: tipCard.bottomAnchor, constant: 12),
            footer.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            footer.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            footer.bottomAnchor.constraint(equalTo: container.bottomAnchor),
        ])

        return container
    }

    // MARK: - 中英文双语文案刷新（含侧边栏语言下拉框）

    func applyLocalization() {
        let setting = SynapseConfigStore.currentLanguageSetting()
        let lang = AppLang.resolve(setting: setting)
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

        // Tab 2
        taskGroupCaption?.stringValue = L10n.t("分组", "Group", lang: lang)
        if let pop = taskGroupPopup {
            pop.removeAllItems()
            pop.addItems(withTitles: [
                L10n.t("按目标会话", "By Target Session", lang: lang),
                L10n.t("按源会话", "By Source Session", lang: lang),
                L10n.t("按任务状态", "By Status", lang: lang),
                L10n.t("按时间平铺", "Flat Timeline", lang: lang),
            ])
            switch SynapseConfigStore.taskGroupBy() {
            case "caller": pop.selectItem(at: 1)
            case "status": pop.selectItem(at: 2)
            case "flat": pop.selectItem(at: 3)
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

        hostIntTitleLabel?.stringValue = L10n.t("3. 宿主一键接入（MCP + 独立 Skill，免手工桥接）", "3. One-Click Host Integration (MCP + Standalone Skill)", lang: lang)
        hostIntButton?.title = L10n.t("一键接入全部", "Connect All Hosts", lang: lang)

        daemonTitleLabel?.stringValue = L10n.t("4. 全机共享守护进程（Unix Domain Socket）", "4. Shared Local Daemon (Unix Domain Socket)", lang: lang)
        daemonDescLabel?.stringValue = L10n.t("所有 Agent 的 CLI 请求均转发给本 App 执行，全机只需授权一次。", "All Agent CLI commands forward to this App so you only authorize once.", lang: lang)

        tipTitleLabel?.stringValue = L10n.t("如果明明勾了仍显示「未授权」（macOS 本地签名常见情况）", "Still showing Missing after toggling? (macOS ad-hoc signing tip)", lang: lang)
        tipBodyLabel?.stringValue = L10n.t(
            "① 点下方「清理旧授权记录」（清掉升级重编前留下的旧哈希记录，单纯关再开开关无效）。\n② 依次点上方两个「去授权」重新勾选 AgentSynapse（找不到时点「在 Finder 显示 App」直接拖进列表；屏幕录制弹窗问重启时先点「以后」）。\n③ 全部勾完后点右下角「重启生效」，窗口会自动弹回前台并全绿。授权期间可点右上角「置顶窗口」或用 Cmd+Tab 切回。",
            "1. Click 'Reset Stale TCC' below to clear old signature hashes (toggling switches off/on does not clear them).\n2. Click both 'Authorize' buttons to re-enable AgentSynapse (use 'Reveal App' to drag it into Settings; click 'Later' if macOS prompts to quit mid-setup).\n3. Click 'Relaunch' once both are enabled. Use 'Pin on Top' or Cmd+Tab anytime to return to this window.",
            lang: lang
        )

        resetTCCButton?.title = L10n.t("清理旧授权记录", "Reset Stale TCC", lang: lang)
        revealAppButton?.title = L10n.t("在 Finder 显示 App", "Reveal App in Finder", lang: lang)
        permRefreshButton?.title = L10n.t("刷新状态", "Refresh", lang: lang)
        relaunchButton?.title = L10n.t("重启生效", "Relaunch", lang: lang)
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

    // MARK: - 刷新全部状态

    func refreshAll(forceTasksRedraw: Bool = false) {
        let curSetting = SynapseConfigStore.currentLanguageSetting()
        let curLang = AppLang.resolve(setting: curSetting)
        let langChanged = (lastAppliedLang != curLang || lastAppliedLangSetting != curSetting)
        if langChanged {
            DispatchTaskSummary.invalidateSessionMetaCache()
            lastTransientHint = nil
            permHintLabel?.stringValue = ""
            lastHostIntCheck = 0
            applyLocalization()
            onLanguageChanged?()
        }
        let perms = Permissions.check(prompt: false)
        refreshRoutingTab()
        refreshPermissionsTab(perms: perms)

        if isRefreshingTasks {
            if forceTasksRedraw || langChanged {
                refreshTasksTab(tasks: recentTasksCache, force: true)
            }
            return
        }
        isRefreshingTasks = true
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let tasks = DispatchTaskSummary.loadRecent(limit: 80)
            DispatchQueue.main.async {
                guard let self else { return }
                self.isRefreshingTasks = false
                let activeTasks = tasks.filter(\.isActive)

                if perms.ready {
                    self.statusPill?.stringValue = activeTasks.isEmpty
                        ? L10n.t("● 权限已就绪 · 守护在线", "● Ready · Daemon Online")
                        : L10n.t("● 权限已就绪 · \(activeTasks.count) 项运行中", "● Ready · \(activeTasks.count) Active")
                    self.statusPill?.textColor = self.accentGreen
                } else {
                    self.statusPill?.stringValue = L10n.t("● 尚缺系统权限", "● Permissions Needed")
                    self.statusPill?.textColor = self.accentAmber
                }

                self.navButtons[.tasks]?.setBadge(activeTasks.isEmpty ? nil : "\(activeTasks.count)")
                self.navButtons[.permissions]?.setNeedsAttention(!perms.ready)

                self.synapseCanvas?.permissionsReady = perms.ready
                self.synapseCanvas?.activeTasks = activeTasks
                self.synapseCanvas?.selectedAgentId = self.selectedAgentId
                self.synapseCanvas?.lang = L10n.current
                self.synapseCanvas?.needsDisplay = true

                self.refreshTasksTab(tasks: tasks, force: forceTasksRedraw || langChanged)
            }
        }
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
                }
            }
        }

        disableAgentButton?.title = L10n.t("禁用", "Disable")
        disableAgentButton?.isEnabled = enabledInstalled.count > 1
        disableAgentButton?.toolTip = enabledInstalled.count > 1
            ? L10n.t("从神经突触画布隐藏该 Agent（随时可在下方恢复）", "Hide this Agent from the canvas (restore anytime below)")
            : L10n.t("至少保留 1 个启用中的 Agent", "Keep at least 1 enabled Agent")

        let activeList = enabledInstalled.isEmpty ? installed : enabledInstalled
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
            saveBarHintLabel?.textColor = accentGreen
        } else {
            configSavedHint?.stringValue = displayCfgPath
            configSavedHint?.textColor = NSColor.white.withAlphaComponent(0.42)
            saveBarHintLabel?.stringValue = L10n.t("当前配置已与磁盘同步", "All changes saved")
            saveBarHintLabel?.textColor = NSColor.white.withAlphaComponent(0.50)
        }

        synapseCanvas?.needsDisplay = true
    }

    private func taskDotColor(_ t: DispatchTaskSummary) -> NSColor {
        if t.isActive { return accentCyan }
        if t.isWarning { return accentAmber }
        if t.status == "woken" || t.status == "queued" || t.status == "notified" || t.status == "done" { return accentGreen }
        return accentRed
    }

    private func buildTaskRowCard(task t: DispatchTaskSummary, index idx: Int, compact: Bool, showActions: Bool = true) -> NSView {
        let card = makeCard()
        if compact {
            card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.032).cgColor
            card.layer?.borderColor = NSColor.white.withAlphaComponent(0.065).cgColor
        }

        let dot = NSView()
        dot.translatesAutoresizingMaskIntoConstraints = false
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 4
        dot.layer?.backgroundColor = taskDotColor(t).cgColor

        let groupTag = t.groupId.map { "  [\($0)]" } ?? ""
        let sessionTag = t.sessionTitle.map { " · 「\($0)」" } ?? ""
        let archivedTag = t.isArchived ? L10n.t(" [已归档]", " [Archived]") : ""
        let line1Text = compact
            ? "\(t.callerAgent) → \(t.targetAgent)  ·  \(t.statusLabel)\(groupTag)"
            : "\(t.callerAgent) → \(t.targetAgent)\(sessionTag)\(archivedTag)  ·  \(t.statusLabel)\(groupTag)"
        let line1 = makeLabel(line1Text, size: compact ? 12.2 : 13, weight: .semibold)

        let shortSession: String? = t.shortTargetSession.isEmpty ? nil : t.shortTargetSession
        let detailParts = [
            t.transport.map { $0.uppercased() },
            L10n.t("派单 #\(t.task.prefix(8))", "Dispatch #\(t.task.prefix(8))"),
            compact ? nil : shortSession.map { L10n.t("会话 \($0)", "Session \($0)") },
            t.promptPreview,
            t.relativeTimeText.isEmpty ? nil : t.relativeTimeText,
        ].compactMap { $0 }
        let line2 = makeLabel(detailParts.joined(separator: "  ·  "), size: 10.8, color: NSColor.white.withAlphaComponent(0.55))

        let btnTitle = t.isArchived
            ? L10n.t("已归档", "Archived")
            : L10n.t("切到会话", "Open Session")

        let focusBtn = NSButton(title: btnTitle, target: self, action: #selector(handleTaskActionButton(_:)))
        focusBtn.translatesAutoresizingMaskIntoConstraints = false
        focusBtn.bezelStyle = .rounded
        focusBtn.controlSize = compact ? .small : .regular
        focusBtn.isEnabled = !t.isArchived
        focusBtn.toolTip = t.isArchived
            ? L10n.t("该会话已在 ZCode 归档，请先在 ZCode 取消归档后再跳转", "Session is archived in ZCode; unarchive it in ZCode first")
            : nil
        focusBtn.tag = idx

        for sub in [dot, line1, line2] { card.addSubview(sub) }
        if showActions { card.addSubview(focusBtn) }

        var rightAnchorTarget: NSLayoutXAxisAnchor = showActions ? focusBtn.leadingAnchor : card.trailingAnchor
        if showActions && !t.isActive {
            let archTitle = t.isSynapseArchived ? L10n.t("恢复", "Restore") : L10n.t("归档", "Archive")
            let archBtn = NSButton(title: archTitle, target: self, action: #selector(handleToggleTaskArchive(_:)))
            archBtn.translatesAutoresizingMaskIntoConstraints = false
            archBtn.bezelStyle = .rounded
            archBtn.controlSize = compact ? .small : .regular
            archBtn.tag = idx
            card.addSubview(archBtn)
            NSLayoutConstraint.activate([
                archBtn.trailingAnchor.constraint(equalTo: focusBtn.leadingAnchor, constant: -6),
                archBtn.centerYAnchor.constraint(equalTo: card.centerYAnchor),
            ])
            rightAnchorTarget = archBtn.leadingAnchor
        }

        NSLayoutConstraint.activate([
            card.heightAnchor.constraint(equalToConstant: compact ? 50 : 60),
            dot.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14),
            dot.centerYAnchor.constraint(equalTo: card.centerYAnchor),
            dot.widthAnchor.constraint(equalToConstant: 8),
            dot.heightAnchor.constraint(equalToConstant: 8),

            line1.topAnchor.constraint(equalTo: card.topAnchor, constant: compact ? 8 : 11),
            line1.leadingAnchor.constraint(equalTo: dot.trailingAnchor, constant: 10),
            line1.trailingAnchor.constraint(lessThanOrEqualTo: rightAnchorTarget, constant: -10),

            line2.topAnchor.constraint(equalTo: line1.bottomAnchor, constant: 3),
            line2.leadingAnchor.constraint(equalTo: line1.leadingAnchor),
            line2.trailingAnchor.constraint(lessThanOrEqualTo: rightAnchorTarget, constant: -10),

        ])
        if showActions {
            NSLayoutConstraint.activate([
                focusBtn.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14),
                focusBtn.centerYAnchor.constraint(equalTo: card.centerYAnchor),
            ])
        }
        return card
    }

    private func updateTaskScopeButtons(lang: AppLang? = nil) {
        let archivedCount = recentTasksCache.filter(\.isSynapseArchived).count
        let activeListCount = recentTasksCache.count - archivedCount
        taskScopeControl?.setLabel(
            L10n.t("活跃 (\(activeListCount))", "Active (\(activeListCount))", lang: lang),
            forSegment: 0
        )
        taskScopeControl?.setLabel(
            L10n.t("已归档 (\(archivedCount))", "Archived (\(archivedCount))", lang: lang),
            forSegment: 1
        )
        taskScopeControl?.selectedSegment = showArchivedTasks ? 1 : 0
        taskScopeControl?.selectedSegmentBezelColor = showArchivedTasks ? modeControlBezel("notify") : modeControlBezel("app")
        taskClearButton?.title = showArchivedTasks
            ? L10n.t("清空归档", "Purge Archived", lang: lang)
            : L10n.t("归档已完成", "Archive Done", lang: lang)
    }

    private func refreshTasksTab(tasks: [DispatchTaskSummary], force: Bool = false) {
        recentTasksCache = tasks
        updateTaskScopeButtons()
        // 必须先确认视图已挂载，绝不在 window == nil 后台预热阶段提前写入指纹导致首次打开空白
        guard let stack = taskStackView else { return }

        let scopeTasks = tasks.filter { showArchivedTasks ? $0.isSynapseArchived : !$0.isSynapseArchived }
        let query = taskSearchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        taskSearchField?.placeholderString = L10n.t("搜索会话 / 派单 / Agent", "Search sessions / dispatches / agents")
        func matches(_ t: DispatchTaskSummary) -> Bool {
            [t.sessionTitle, t.callerTitle, t.promptPreview, t.targetAgent, t.callerAgent,
             t.targetSession, t.callerSession, t.task, t.statusLabel, t.groupId]
                .contains { ($0 ?? "").lowercased().contains(query) }
        }
        let groupMode = SynapseConfigStore.taskGroupBy()
        let sessionMode = (groupMode == "target" || groupMode == "caller")
        func sessionKeyOf(_ t: DispatchTaskSummary) -> String {
            if groupMode == "caller" {
                let cs = t.callerSession.isEmpty ? "local" : t.callerSession
                return "caller:\(t.callerAgent):\(cs)"
            }
            return t.targetSession.isEmpty ? "one-shot:\(t.task)" : "target:\(t.targetAgent):\(t.targetSession)"
        }
        let visibleTasks: [DispatchTaskSummary]
        if query.isEmpty {
            visibleTasks = scopeTasks
        } else if sessionMode {
            // 按会话分组（目标会话 / 源会话）时以会话为单位命中：会话里任一派单匹配，就保留整个会话
            let hit = Set(scopeTasks.filter(matches).map(sessionKeyOf))
            visibleTasks = scopeTasks.filter { hit.contains(sessionKeyOf($0)) }
        } else {
            visibleTasks = scopeTasks.filter(matches)
        }
        displayedTasksCache = visibleTasks

        let fp = "\(L10n.current.rawValue)|q=\(query)|\(showArchivedTasks ? 1 : 0)|\(groupMode)|\(groupExpandState.sorted { $0.key < $1.key }.map { "\($0.key)=\($0.value ? 1 : 0)" }.joined(separator: ","))|"
            + visibleTasks.map { "\($0.task):\($0.status):\($0.updatedAt):\($0.isArchived ? 1 : 0):\($0.synapseArchivedAt ?? 0):\($0.sessionTitle ?? ""):\($0.callerTitle ?? "")" }.joined(separator: ";")
        if !force && fp == lastRenderedTasksFingerprint {
            return
        }
        lastRenderedTasksFingerprint = fp
        let activeCount = visibleTasks.filter(\.isActive).count

        for view in stack.arrangedSubviews {
            stack.removeArrangedSubview(view)
            view.removeFromSuperview()
        }

        if visibleTasks.isEmpty {
            taskSummaryLabel?.stringValue = !query.isEmpty
                ? L10n.t("没有匹配「\(taskSearchQuery)」的\(showArchivedTasks ? "已归档" : "活跃")记录", "No \(showArchivedTasks ? "archived" : "active") match for “\(taskSearchQuery)”")
                : (showArchivedTasks
                ? L10n.t("已归档列表为空", "No archived dispatches")
                : L10n.t("暂无活跃派单记录", "No active dispatches yet"))
            let emptyCard = makeCard()
            let t1 = makeLabel(
                showArchivedTasks
                    ? L10n.t("暂无已归档派单", "No Archived Dispatches")
                    : L10n.t("暂无跨 Agent 派单记录", "No Cross-Agent Dispatches Yet"),
                size: 14,
                weight: .semibold,
                color: NSColor.white.withAlphaComponent(0.86)
            )
            t1.alignment = .center
            let t2 = makeLabel(
                showArchivedTasks
                    ? L10n.t("点击活跃列表中的「归档」或「归档已完成」后，历史记录会安全收纳在这里，随时可恢复。", "Archived dispatches are safely stored here and can be restored anytime.")
                    : L10n.t("当 AGY / Codex / ZCode / Claude 通过 synapse 互相派单时，神经信号与任务会实时出现在这里。", "Live tasks and synaptic arcs appear here whenever AGY, Codex, ZCode, or Claude dispatch via synapse."),
                size: 11.5,
                color: NSColor.white.withAlphaComponent(0.55)
            )
            t2.alignment = .center
            emptyCard.addSubview(t1)
            emptyCard.addSubview(t2)
            NSLayoutConstraint.activate([
                emptyCard.heightAnchor.constraint(equalToConstant: 96),
                t1.centerXAnchor.constraint(equalTo: emptyCard.centerXAnchor),
                t1.topAnchor.constraint(equalTo: emptyCard.topAnchor, constant: 24),
                t2.centerXAnchor.constraint(equalTo: emptyCard.centerXAnchor),
                t2.topAnchor.constraint(equalTo: t1.bottomAnchor, constant: 8),
                t2.leadingAnchor.constraint(greaterThanOrEqualTo: emptyCard.leadingAnchor, constant: 16),
                t2.trailingAnchor.constraint(lessThanOrEqualTo: emptyCard.trailingAnchor, constant: -16),
            ])
            stack.addArrangedSubview(emptyCard)
            emptyCard.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            return
        }

        // 平铺时间流模式
        if groupMode == "flat" {
            taskSummaryLabel?.stringValue = showArchivedTasks
                ? L10n.t("已归档 \(visibleTasks.count) 条历史派单（可随时点「恢复」放回活跃列表）", "\(visibleTasks.count) archived dispatch(es) (click Restore anytime)")
                : L10n.t("运行中 \(activeCount) 项 · 共 \(visibleTasks.count) 条活跃派单", "\(activeCount) active · \(visibleTasks.count) dispatch(es)")
            for (idx, t) in visibleTasks.enumerated() {
                let card = buildTaskRowCard(task: t, index: idx, compact: false)
                stack.addArrangedSubview(card)
                card.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
            return
        }

        // 分组视图：按目标会话 / 按源会话 / 按状态聚合
        struct TaskGroup {
            let key: String
            let title: String
            let subtitle: String
            let agentForIcon: String?
            let appForIcon: String?
            let representativeIndex: Int
            let canJumpFromHeader: Bool
            let isArchived: Bool
            var items: [(Int, DispatchTaskSummary)]
        }

        var groupOrder: [String] = []
        var groupMap: [String: TaskGroup] = [:]

        for (idx, t) in visibleTasks.enumerated() {
            let gKey: String
            let gTitle: String
            let gSub: String
            let iconAgent: String?
            let iconApp: String?
            let headerJump: Bool

            switch groupMode {
            case "caller":
                let cs = t.callerSession.isEmpty ? "local" : t.callerSession
                gKey = "caller:\(t.callerAgent):\(cs)"
                let shortC = t.shortCallerSession.isEmpty ? "local" : t.shortCallerSession
                gTitle = t.callerTitle ?? "\(t.callerAgent) (\(shortC))"
                gSub = t.callerAgent == "cli"
                    ? L10n.t("终端直连发起", "Dispatched via Terminal CLI")
                    : L10n.t("源会话 · \(t.callerAgent) (\(shortC))", "Source · \(t.callerAgent) (\(shortC))")
                iconAgent = t.callerAgent
                iconApp = SynapseConfigStore.currentApp(for: t.callerAgent)
                headerJump = false
            case "status":
                let bucket: String
                if t.isActive {
                    bucket = "active"
                    gTitle = L10n.t("运行中 / 等待汇聚", "Active / Waiting")
                    gSub = L10n.t("正在执行或等待并行汇总的任务", "Tasks currently running or waiting on Barrier")
                } else if t.isWarning {
                    bucket = "warning"
                    gTitle = L10n.t("需关注 / 退避重试", "Attention / Deferred")
                    gSub = L10n.t("因忙碌、草稿或异常退避的任务", "Deferred due to busy user, draft, or interruption")
                } else if t.status == "woken" || t.status == "queued" || t.status == "notified" || t.status == "done" {
                    bucket = "done"
                    gTitle = L10n.t("已完成 / 已唤醒", "Completed / Woken")
                    gSub = L10n.t("已收口并可验收的派单", "Finished dispatches")
                } else {
                    bucket = "closed"
                    gTitle = L10n.t("已取消 / 失败", "Cancelled / Failed")
                    gSub = L10n.t("主动取消或执行失败的历史记录", "Cancelled or failed records")
                }
                gKey = "status:\(bucket)"
                iconAgent = nil
                iconApp = nil
                headerJump = false
            default:
                // 默认按目标会话分组：会话真实名称放主标题，Agent 与短 ID 退到副标题！
                let ts = t.targetSession.isEmpty ? "one-shot:\(t.task.prefix(8))" : t.targetSession
                gKey = "target:\(t.targetAgent):\(ts)"
                let resolvedName = t.sessionTitle
                    ?? t.promptPreview
                    ?? (t.shortTargetSession.isEmpty ? L10n.t("单次会话", "One-shot") : t.shortTargetSession)
                let archTag = t.isArchived ? L10n.t(" [已归档]", " [Archived]") : ""
                gTitle = "\(resolvedName)\(archTag)"
                gSub = t.shortTargetSession.isEmpty
                    ? "\(t.targetAgent) · \(t.transport?.uppercased() ?? "CLI")"
                    : L10n.t("\(t.targetAgent) · 会话 \(t.shortTargetSession)", "\(t.targetAgent) · Session \(t.shortTargetSession)")
                iconAgent = t.targetAgent
                iconApp = t.targetAppName
                headerJump = false
            }

            if var existing = groupMap[gKey] {
                existing.items.append((idx, t))
                groupMap[gKey] = existing
            } else {
                groupOrder.append(gKey)
                groupMap[gKey] = TaskGroup(
                    key: gKey,
                    title: gTitle,
                    subtitle: gSub,
                    agentForIcon: iconAgent,
                    appForIcon: iconApp,
                    representativeIndex: idx,
                    canJumpFromHeader: headerJump,
                    isArchived: (groupMode == "caller") ? false : t.isArchived,
                    items: [(idx, t)]
                )
            }
        }

        // 按状态分组时固定优先级排序（运行中 > 需关注 > 已完成 > 已取消）
        if groupMode == "status" {
            let order = ["status:active", "status:warning", "status:done", "status:closed"]
            groupOrder.sort { (order.firstIndex(of: $0) ?? 99) < (order.firstIndex(of: $1) ?? 99) }
        }

        taskSummaryLabel?.stringValue = showArchivedTasks
            ? L10n.t(
                "已归档 \(groupOrder.count) 组 / 共 \(visibleTasks.count) 条（点「恢复」可随时放回活跃列表）",
                "Archived: \(groupOrder.count) group(s) / \(visibleTasks.count) dispatch(es)"
            )
            : L10n.t(
                "运行中 \(activeCount) 项 · \(groupOrder.count) 组 / 共 \(visibleTasks.count) 条派单",
                "\(activeCount) active · \(groupOrder.count) group(s) / \(visibleTasks.count) dispatch(es)"
            )

        for (gIdx, key) in groupOrder.enumerated() {
            guard let g = groupMap[key] else { continue }
            let hasActive = g.items.contains { $0.1.isActive }
            // 记忆用户的展开/收起；没有记录时默认只展开「活跃」视图里的第一个分组
            let defaultExpanded = (gIdx == 0 && !showArchivedTasks)
            // 搜索时自动展开全部命中的分组，方便直接看到结果；不改写已记忆的展开状态
            let isCollapsed = query.isEmpty ? !(groupExpandState[groupStateKey(key)] ?? defaultExpanded) : false

            let groupBox = makeCard()
            let vStack = NSStackView()
            vStack.translatesAutoresizingMaskIntoConstraints = false
            vStack.orientation = .vertical
            vStack.alignment = .leading
            vStack.spacing = 6
            groupBox.addSubview(vStack)

            // 组头（可点击折叠/展开）
            let header = ClickableCardView()
            header.translatesAutoresizingMaskIntoConstraints = false
            header.onClick = { [weak self] in
                guard let self else { return }
                self.setGroupExpanded(key, isCollapsed)
                self.refreshTasksTab(tasks: self.recentTasksCache, force: true)
            }

            let chevron = makeLabel(isCollapsed ? "▸" : "▾", size: 12, weight: .bold, color: NSColor.white.withAlphaComponent(0.62))

            let gTitleLbl = makeLabel(g.title, size: 13.2, weight: .semibold)
            let countActive = g.items.filter { $0.1.isActive }.count
            let countText = countActive > 0
                ? L10n.t("\(countActive) 运行中 / \(g.items.count) 条", "\(countActive) active / \(g.items.count)")
                : L10n.t("\(g.items.count) 条派单", "\(g.items.count) dispatch(es)")
            let latestRel = g.items.first?.1.relativeTimeText ?? ""
            let gSubLbl = makeLabel(
                [g.subtitle, countText, latestRel.isEmpty ? nil : latestRel].compactMap { $0 }.joined(separator: "  ·  "),
                size: 10.8,
                color: hasActive ? accentCyan : NSColor.white.withAlphaComponent(0.55)
            )

            header.addSubview(chevron)
            header.addSubview(gTitleLbl)
            header.addSubview(gSubLbl)

            var leftAnchorTarget: NSLayoutXAxisAnchor = chevron.trailingAnchor
            var leftPad: CGFloat = 8

            if let ag = g.agentForIcon, let ap = g.appForIcon, let iconImg = AgentIconResolver.icon(for: ag, appName: ap) {
                let iv = NSImageView()
                iv.translatesAutoresizingMaskIntoConstraints = false
                iv.image = iconImg
                iv.imageScaling = .scaleProportionallyUpOrDown
                header.addSubview(iv)
                NSLayoutConstraint.activate([
                    iv.leadingAnchor.constraint(equalTo: chevron.trailingAnchor, constant: 8),
                    iv.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                    iv.widthAnchor.constraint(equalToConstant: 24),
                    iv.heightAnchor.constraint(equalToConstant: 24),
                ])
                leftAnchorTarget = iv.trailingAnchor
                leftPad = 9
            }

            var rightEdgeAnchor: NSLayoutXAxisAnchor = header.trailingAnchor
            var rightPad: CGFloat = -10

            if sessionMode {
                // 按会话分组（目标会话 / 源会话）：归档 / 恢复 / 跳转都收口在会话头，作用于整个会话下的全部派单
                let isCallerGroup = (groupMode == "caller")
                let repTask = g.items.first?.1
                let showJump = !isCallerGroup || (repTask?.callerAgent != "cli")
                let groupArchived = g.items.allSatisfy { $0.1.isSynapseArchived }
                let groupHasActive = g.items.contains { $0.1.isActive }
                let aBtn = NSButton(
                    title: groupArchived ? L10n.t("恢复", "Restore") : L10n.t("归档", "Archive"),
                    target: self,
                    action: #selector(handleToggleSessionArchive(_:))
                )
                aBtn.translatesAutoresizingMaskIntoConstraints = false
                aBtn.bezelStyle = .rounded
                aBtn.controlSize = .small
                aBtn.isEnabled = groupArchived || !groupHasActive
                aBtn.toolTip = (!groupArchived && groupHasActive) ? L10n.t("会话内仍有运行中的派单，结束后才能归档", "Session still has running dispatches") : nil
                aBtn.tag = g.representativeIndex
                header.addSubview(aBtn)

                if showJump {
                    let jBtn = NSButton(
                        title: g.isArchived ? L10n.t("已归档", "Archived") : L10n.t("切到会话", "Open Session"),
                        target: self,
                        action: isCallerGroup ? #selector(handleCallerSessionJumpButton(_:)) : #selector(handleTaskActionButton(_:))
                    )
                    jBtn.translatesAutoresizingMaskIntoConstraints = false
                    jBtn.bezelStyle = .rounded
                    jBtn.controlSize = .small
                    jBtn.isEnabled = !g.isArchived
                    jBtn.tag = g.representativeIndex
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
                rightEdgeAnchor = aBtn.leadingAnchor
                rightPad = -10
            } else if g.canJumpFromHeader {
                let jBtn = NSButton(
                    title: g.isArchived ? L10n.t("已归档", "Archived") : L10n.t("切到会话", "Open Session"),
                    target: self,
                    action: #selector(handleTaskActionButton(_:))
                )
                jBtn.translatesAutoresizingMaskIntoConstraints = false
                jBtn.bezelStyle = .rounded
                jBtn.isEnabled = !g.isArchived
                jBtn.tag = g.representativeIndex
                header.addSubview(jBtn)
                NSLayoutConstraint.activate([
                    jBtn.trailingAnchor.constraint(equalTo: header.trailingAnchor, constant: -4),
                    jBtn.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                ])
                rightEdgeAnchor = jBtn.leadingAnchor
                rightPad = -10
            }

            NSLayoutConstraint.activate([
                header.heightAnchor.constraint(equalToConstant: 44),
                chevron.leadingAnchor.constraint(equalTo: header.leadingAnchor, constant: 4),
                chevron.centerYAnchor.constraint(equalTo: header.centerYAnchor),
                chevron.widthAnchor.constraint(equalToConstant: 14),

                gTitleLbl.topAnchor.constraint(equalTo: header.topAnchor, constant: 6),
                gTitleLbl.leadingAnchor.constraint(equalTo: leftAnchorTarget, constant: leftPad),
                gTitleLbl.trailingAnchor.constraint(lessThanOrEqualTo: rightEdgeAnchor, constant: rightPad),

                gSubLbl.topAnchor.constraint(equalTo: gTitleLbl.bottomAnchor, constant: 2),
                gSubLbl.leadingAnchor.constraint(equalTo: gTitleLbl.leadingAnchor),
                gSubLbl.trailingAnchor.constraint(lessThanOrEqualTo: rightEdgeAnchor, constant: rightPad),
            ])

            vStack.addArrangedSubview(header)
            header.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true

            if !isCollapsed {
                for (itemIdx, itemTask) in g.items {
                    let row = buildTaskRowCard(task: itemTask, index: itemIdx, compact: true, showActions: !sessionMode)
                    vStack.addArrangedSubview(row)
                    row.widthAnchor.constraint(equalTo: vStack.widthAnchor).isActive = true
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
        daemonStatusLabel?.stringValue = sockOK
            ? L10n.t("守护在线 · PID \(pid) · Socket: \(displaySock)", "Daemon Online · PID \(pid) · Socket: \(displaySock)")
            : L10n.t("守护未监听 · PID \(pid)", "Daemon Offline · PID \(pid)")
        daemonStatusLabel?.textColor = sockOK ? accentGreen : accentRed

        let now = Date().timeIntervalSince1970
        if now - lastHostIntCheck > 15.0 {
            refreshHostIntegrationStatus(force: false)
        }
    }

    private func synapseCLIPath() -> String? {
        let localBin = (NSHomeDirectory() as NSString).appendingPathComponent(".local/bin/synapse")
        if FileManager.default.isExecutableFile(atPath: localBin) {
            return localBin
        }
        return LocalEnvironmentDetector.findExecutable("synapse")
    }

    private func refreshHostIntegrationStatus(force: Bool) {
        if isRefreshingHostInt && !force { return }
        guard let cli = synapseCLIPath() else {
            hostIntSubLabel?.stringValue = L10n.t("未找到 synapse CLI（请先运行 install.sh）", "synapse CLI not found (run install.sh first)")
            return
        }
        isRefreshingHostInt = true
        lastHostIntCheck = Date().timeIntervalSince1970
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: cli)
            proc.arguments = ["integrate", "status"]
            let pipe = Pipe()
            proc.standardOutput = pipe
            proc.standardError = Pipe()
            var summaryText = ""
            var allReady = false
            do {
                try proc.run()
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                proc.waitUntilExit()
                if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   let hosts = obj["hosts"] as? [[String: Any]] {
                    let installed = hosts.filter { ($0["installed"] as? Bool) == true }
                    let readyCount = obj["readyCount"] as? Int ?? 0
                    allReady = !installed.isEmpty && readyCount == installed.count
                    let parts = installed.map { h -> String in
                        let title = h["title"] as? String ?? ""
                        let mcpOk = (h["mcpConfigured"] as? Bool) == true
                        let skillOk = (h["skillConfigured"] as? Bool) == true
                        let badge = (mcpOk && skillOk) ? "✓" : (mcpOk || skillOk ? "◐" : "○")
                        return "\(title) \(badge)"
                    }
                    summaryText = L10n.t(
                        "已接入 \(readyCount)/\(installed.count)：\(parts.joined(separator: " · "))",
                        "Connected \(readyCount)/\(installed.count): \(parts.joined(separator: " · "))"
                    )
                }
            } catch {}
            DispatchQueue.main.async {
                guard let self else { return }
                self.isRefreshingHostInt = false
                if !summaryText.isEmpty {
                    self.hostIntSubLabel?.stringValue = summaryText
                    self.hostIntSubLabel?.textColor = allReady ? self.accentGreen : NSColor.white.withAlphaComponent(0.72)
                }
            }
        }
    }

    @objc private func handleIntegrateHosts() {
        guard let cli = synapseCLIPath() else { return }
        hostIntButton?.isEnabled = false
        hostIntSubLabel?.stringValue = L10n.t("正在自动写入 MCP 与独立 Skill…", "Connecting MCP & Skill into installed hosts…")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: cli)
            proc.arguments = ["integrate", "apply"]
            let pipe = Pipe()
            proc.standardOutput = pipe
            proc.standardError = Pipe()
            var ok = false
            do {
                try proc.run()
                _ = pipe.fileHandleForReading.readDataToEndOfFile()
                proc.waitUntilExit()
                ok = (proc.terminationStatus == 0)
            } catch {}
            DispatchQueue.main.async {
                guard let self else { return }
                self.hostIntButton?.isEnabled = true
                if ok {
                    self.permHintLabel?.stringValue = L10n.t(
                        "✓ 已自动把 Agent Synapse（MCP + Skill）接入本机全部已装 Agent！重启对应 Agent 即可直接生效。",
                        "✓ Connected Agent Synapse (MCP + Skill) to all installed hosts! Restart each Agent to activate."
                    )
                    self.permHintLabel?.textColor = self.accentGreen
                } else {
                    self.permHintLabel?.stringValue = L10n.t("接入失败，请检查目标宿主配置文件权限。", "Integration failed; check host config permissions.")
                    self.permHintLabel?.textColor = self.accentAmber
                }
                self.refreshHostIntegrationStatus(force: true)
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
    }

    @objc private func handleLanguagePopupChanged(_ sender: NSPopUpButton) {
        let codes = ["auto", "zh", "en"]
        let idx = sender.indexOfSelectedItem
        guard idx >= 0 && idx < codes.count else { return }
        SynapseConfigStore.setLanguage(codes[idx])
        DispatchTaskSummary.invalidateSessionMetaCache()
        lastTransientHint = nil
        permHintLabel?.stringValue = ""
        lastHostIntCheck = 0
        applyLocalization()
        refreshAll(forceTasksRedraw: true)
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

    @objc private func handleSaveConfig() {
        ensureDraftLoaded()
        if let meta = SynapseConfigStore.installedAgents.first(where: { $0.id == selectedAgentId }),
           draftMode(for: meta.id) == "acp",
           let field = inspectorACPField {
            draftACPCommands[meta.id] = field.stringValue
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
        flashConfigSaved(L10n.t("已保存配置到 \(displayCfg)", "Saved to \(displayCfg)"))
        refreshRoutingTab()
    }

    @objc private func handleRevertConfig() {
        reloadDraftFromDisk()
        flashConfigSaved(L10n.t("已还原为上次保存的配置", "Reverted to saved configuration"))
        refreshRoutingTab()
    }

    private func flashConfigSaved(_ text: String) {
        let msg = "✓ " + text
        lastTransientHint = msg
        saveBarHintLabel?.stringValue = msg
        saveBarHintLabel?.textColor = accentGreen
    }

    @objc private func handleRevealConfig() {
        let url = SynapseConfigStore.configURL
        if !FileManager.default.fileExists(atPath: url.path) {
            SynapseConfigStore.save(SynapseConfigStore.load())
        }
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    @objc private func handleTaskGroupChanged(_ sender: NSPopUpButton) {
        let modes = ["target", "caller", "status", "flat"]
        let idx = sender.indexOfSelectedItem
        guard idx >= 0 && idx < modes.count else { return }
        SynapseConfigStore.setTaskGroupBy(modes[idx])
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleTaskSearchChanged(_ sender: NSSearchField) {
        taskSearchQuery = sender.stringValue
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleTaskScopeChanged(_ sender: NSSegmentedControl) {
        showArchivedTasks = (sender.selectedSegment == 1)
        refreshTasksTab(tasks: recentTasksCache, force: true)
    }

    @objc private func handleToggleTaskArchive(_ sender: NSButton) {
        let idx = sender.tag
        guard idx >= 0 && idx < displayedTasksCache.count else { return }
        let task = displayedTasksCache[idx]
        let targetArchived = !task.isSynapseArchived
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            _ = SynapseConfigStore.setTaskArchived(taskId: task.task, archived: targetArchived)
            DispatchQueue.main.async {
                self?.refreshAll(forceTasksRedraw: true)
            }
        }
    }

    /// 按会话整体归档 / 恢复：支持「按目标会话」与「按源会话」两种分组，一次处理整组派单
    @objc private func handleToggleSessionArchive(_ sender: NSButton) {
        let idx = sender.tag
        guard idx >= 0 && idx < displayedTasksCache.count else { return }
        let rep = displayedTasksCache[idx]
        let groupMode = SynapseConfigStore.taskGroupBy()
        let same: [DispatchTaskSummary]
        if groupMode == "caller" {
            let repSess = rep.callerSession.isEmpty ? "local" : rep.callerSession
            same = displayedTasksCache.filter {
                let s = $0.callerSession.isEmpty ? "local" : $0.callerSession
                return $0.callerAgent == rep.callerAgent && s == repSess
            }
        } else {
            same = displayedTasksCache.filter {
                $0.targetAgent == rep.targetAgent
                    && (rep.targetSession.isEmpty ? $0.task == rep.task : $0.targetSession == rep.targetSession)
            }
        }
        let targetArchived = !same.allSatisfy { $0.isSynapseArchived }
        let ids = same.filter { targetArchived ? !$0.isActive : true }.map { $0.task }
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            for id in ids { _ = SynapseConfigStore.setTaskArchived(taskId: id, archived: targetArchived) }
            DispatchQueue.main.async { self?.refreshAll(forceTasksRedraw: true) }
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
                "将永久删除 \(count) 条已归档派单及对应过程文件，此操作不可撤销。活跃列表和运行中任务不受影响。",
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
            let groupMode = SynapseConfigStore.taskGroupBy()
            let sessionMode = (groupMode == "target" || groupMode == "caller")
            let candidates = recentTasksCache.filter { !$0.isSynapseArchived && !$0.isActive && !$0.isWarning }
            let preview = sessionMode ? SynapseConfigStore.archiveCompletedSessions(by: groupMode, dryRun: true) : (0, candidates.count)
            let total = sessionMode ? preview.1 : candidates.count
            guard total > 0 else {
                taskSummaryLabel?.stringValue = sessionMode
                    ? L10n.t("暂无可归档的会话（会话内仍有运行中派单的不会归档）", "No sessions ready to archive (sessions with running dispatches are skipped)")
                    : L10n.t("暂无可归档的已完成派单", "No completed dispatches to archive")
                return
            }
            let alert = NSAlert()
            alert.alertStyle = .informational
            if sessionMode {
                alert.messageText = L10n.t("归档已完成的会话？", "Archive completed sessions?")
                alert.informativeText = L10n.t(
                    "将整体归档 \(preview.0) 个会话（共 \(preview.1) 条派单）。只有会话内所有派单都已结束才会归档；仍有运行中或待重试派单的会话保持不动。不删除磁盘文件，可在「已归档」里按会话恢复。",
                    "Archives \(preview.0) whole session(s) (\(preview.1) dispatches). Sessions that still have running or deferred dispatches are left untouched. Files are kept; restore per session from Archived."
                )
            } else {
                alert.messageText = L10n.t("归档已完成的历史派单？", "Archive completed dispatches?")
                alert.informativeText = L10n.t(
                    "将把 \(candidates.count) 条已结束的派单移入「已归档」列表（不删除磁盘文件，随时可恢复）。运行中与待重试任务保持不动。",
                    "Moves \(candidates.count) completed dispatch(es) into the Archived list. Files are kept and can be restored anytime."
                )
            }
            alert.addButton(withTitle: L10n.t("归档", "Archive"))
            alert.addButton(withTitle: L10n.t("取消", "Cancel"))
            guard alert.runModal() == .alertFirstButtonReturn else { return }

            taskClearButton?.isEnabled = false
            DispatchQueue.global(qos: .utility).async { [weak self] in
                let sessions: Int
                let moved: Int
                if sessionMode {
                    let r = SynapseConfigStore.archiveCompletedSessions(by: groupMode)
                    sessions = r.sessions; moved = r.dispatches
                } else {
                    sessions = 0; moved = SynapseConfigStore.archiveAllCompletedTasks()
                }
                DispatchQueue.main.async {
                    guard let self else { return }
                    self.taskClearButton?.isEnabled = true
                    self.refreshAll(forceTasksRedraw: true)
                    self.taskSummaryLabel?.stringValue = sessionMode
                        ? L10n.t("✓ 已归档 \(sessions) 个会话（\(moved) 条派单），可在「已归档」按会话恢复", "✓ Archived \(sessions) session(s) (\(moved) dispatches); restore from Archived")
                        : L10n.t("✓ 已将 \(moved) 条历史派单移入「已归档」列表（随时可恢复）", "✓ Archived \(moved) dispatch(es) (restore anytime in Archived tab)")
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
        let idx = sender.tag
        guard idx >= 0 && idx < displayedTasksCache.count else { return }
        let task = displayedTasksCache[idx]
        performTaskJump(task)
    }

    @objc private func handleCallerSessionJumpButton(_ sender: NSButton) {
        let idx = sender.tag
        guard idx >= 0 && idx < displayedTasksCache.count else { return }
        let task = displayedTasksCache[idx]
        performCallerSessionJump(task)
    }

    func performCallerSessionJump(_ task: DispatchTaskSummary) {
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
        taskSummaryLabel?.stringValue = L10n.t("正在切到 \(callerApp)…", "Opening \(callerApp)…")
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
                        "已打开 \(callerApp)，但左侧栏未见「\(st)」（可能已折叠或归档）",
                        "Opened \(callerApp), but '\(st)' was not visible in sidebar (collapsed or archived)"
                    )
                }
            }
        }
    }

    func performTaskJump(_ task: DispatchTaskSummary) {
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

        // 桌面 App 会话：后台线程执行（若 App 未打开会自动拉起，不阻塞主界面），结果在任务监控台顶栏给清晰提示
        let targetApp = task.targetAppName
        let sessTitle = task.sessionTitle
        taskSummaryLabel?.stringValue = L10n.t("正在切到 \(targetApp)…", "Opening \(targetApp)…")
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
                        "已打开 \(targetApp)，但左侧栏未见「\(st)」（可能已折叠或归档）",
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
        DispatchTaskSummary.invalidateSessionMetaCache()
        inspectorAppPopupKey = ""
        refreshAll(forceTasksRedraw: true)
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

    init(startHidden: Bool = false) {
        self.startHidden = startHidden
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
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
                let tasks = DispatchTaskSummary.loadRecent(limit: 80)
                if let hit = tasks.first(where: { $0.task == tid || $0.task.hasPrefix(tid) }) {
                    // 点击系统通知直达目标会话：压制 macOS 激活本 App 时自动弹主窗口，并主动让出前台避免遮挡目标 App
                    self.suppressBecomeActiveUntil = Date().addingTimeInterval(2.5)
                    self.lastHiddenAt = Date()
                    self.console.hideForJump()
                    NSApp.hide(nil)
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                        self.console.performTaskJump(hit)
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
        // 仅在 --background 启动时不主动弹窗抢焦点
        NSApp.setActivationPolicy(.regular)
        if !startHidden {
            console.show()
        }

        // 后台懒执行历史积压清理（默认保留 14 天 / 最多 200 条终态记录，每 6 小时最多扫一次，不碰运行中任务）
        DispatchQueue.global(qos: .background).async {
            SynapseConfigStore.pruneIfDue()
        }

        timer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.refreshStatusButton()
            if self.console.isWindowVisible {
                self.console.refreshAll()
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

    private func refreshStatusButton() {
        guard let button = statusItem.button else { return }
        let perms = Permissions.check(prompt: false)
        let activeCount = DispatchTaskSummary.loadRecent(limit: 20).filter(\.isActive).count
        let symbol = perms.ready ? "point.3.connected.trianglepath.dotted" : "exclamationmark.triangle"
        if let img = NSImage(systemSymbolName: symbol, accessibilityDescription: "Agent Synapse") {
            img.isTemplate = true
            button.image = img
        }
        button.title = activeCount > 0 ? " \(activeCount)" : ""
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

        let tasks = DispatchTaskSummary.loadRecent(limit: 6)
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
                let sessTag = t.sessionTitle.map { " [\($0)]" } ?? ""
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
