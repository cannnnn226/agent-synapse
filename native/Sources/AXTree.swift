import AppKit
import ApplicationServices
import Foundation

// MARK: - macOS 原生 Accessibility (AX) 树读取与输入框草稿核查

enum AXTreeReader {
    private static let interactiveRoles: Set<String> = [
        "AXButton", "AXTextField", "AXTextArea", "AXComboBox", "AXSearchField",
        "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton",
        "AXTabGroup", "AXTab", "AXLink", "AXMenuItem", "AXWebArea",
    ]

    private static let textInputRoles: Set<String> = [
        "AXTextArea", "AXTextField", "AXComboBox", "AXSearchField",
    ]

    /// 唤醒 Electron / Chromium 应用（ZCode、Antigravity、Cursor、VS Code 等）的原生 AX DOM 树，
    /// 并设置单次 AX IPC 超时上限（1.5s），防止卡死子节点把单次查询拖成 6s+ 慢路径。
    /// 跳过隐藏/折叠或完全位于窗口视口之外的失活 AXWebArea 子树，避免双页面/大历史会话耗尽 25000 节点预算而误报 no_composer_found。
    static func isInactiveHiddenWebArea(_ elem: AXUIElement, role: String, windowFrame: RectDTO?) -> Bool {
        guard role == "AXWebArea" else { return false }
        guard let f = frameAttr(elem) else { return false }
        if f.width <= 1.0 || f.height <= 1.0 { return true }
        if let wf = windowFrame, wf.width > 10.0, wf.height > 10.0 {
            let margin = 50.0
            let disjointX = (f.x + f.width) < (wf.x - margin) || f.x > (wf.x + wf.width + margin)
            let disjointY = (f.y + f.height) < (wf.y - margin) || f.y > (wf.y + wf.height + margin)
            if disjointX || disjointY { return true }
        }
        return false
    }

    static func ensureElectronAccessibility(appElem: AXUIElement) {
        AXUIElementSetMessagingTimeout(appElem, 1.5)
        var fastWinRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &fastWinRef) == .success,
           let first = (fastWinRef as? [AXUIElement])?.first,
           childrenOf(first).count > 4 {
            return
        }
        _ = AXUIElementSetAttributeValue(appElem, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        _ = AXUIElementSetAttributeValue(appElem, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
        let deadline = Date().addingTimeInterval(0.65)
        while Date() < deadline {
            var windowsRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
               let first = (windowsRef as? [AXUIElement])?.first,
               childrenOf(first).count > 4 {
                return
            }
            usleep(100_000)
        }
    }

    static func readAppTree(pid: Int32, windowTitle: String?, maxDepth: Int, maxNodes: Int, onlyInteractive: Bool) -> [AXNodeDTO] {
        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)
        var windowsRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
              let windows = windowsRef as? [AXUIElement] else {
            return []
        }

        let matchedWindows: [AXUIElement]
        if let filter = windowTitle, !filter.isEmpty {
            matchedWindows = windows.filter { windowMatchesTitleFilter(in: $0, filter: filter) }
        } else {
            matchedWindows = windows
        }

        var budget = max(maxNodes, 1)
        var out: [AXNodeDTO] = []
        for win in matchedWindows {
            guard budget > 0 else { break }
            if let node = dumpElement(win, depth: 0, maxDepth: maxDepth, budget: &budget, onlyInteractive: onlyInteractive) {
                out.append(node)
            }
        }
        return out
    }

    /// 规范化换行符（保留外侧空格与换行，避免静默裁剪用户正文前后空白）
    static func normalizeComposerText(_ text: String) -> String {
        text.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
    }

    /// 检查输入框后代及同级父容器（1 层内）是否存在已挂载的附件/图片芯片，防止后台写入破坏或误删附件
    static func hasComposerAttachments(_ elem: AXUIElement) -> Bool {
        let attachmentMarkers = ["attachment", "remove attachment", "remove image", "remove file", "附件", "移除图片", "移除文件"]
        var found = false
        var visited = 0
        func checkNode(_ node: AXUIElement, depth: Int) {
            guard !found, depth <= 8, visited < 240 else { return }
            visited += 1
            for child in childrenOf(node) {
                let role = stringAttr(child, kAXRoleAttribute) ?? ""
                if role == "AXImage" || role == "AXFile" {
                    found = true
                    return
                }
                let label = ((stringAttr(child, kAXDescriptionAttribute) ?? "") + " " + (stringAttr(child, kAXTitleAttribute) ?? "")).lowercased()
                if !label.isEmpty && attachmentMarkers.contains(where: { label.contains($0) }) {
                    found = true
                    return
                }
                checkNode(child, depth: depth + 1)
            }
        }
        checkNode(elem, depth: 0)
        if found { return true }

        // 检查同级容器内的附件/图片节点（普通父容器检查全部兄弟；AXWindow/AXWebArea 仅检查紧邻输入框 120pt 内的兄弟）
        var parentRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(elem, kAXParentAttribute as CFString, &parentRef) == .success,
           let parentObj = parentRef {
            let parentElem = parentObj as! AXUIElement
            let pRole = stringAttr(parentElem, kAXRoleAttribute) ?? ""
            let isTopContainer = (pRole == "AXWindow" || pRole == "AXWebArea")
            let compFrame = frameAttr(elem)
            if pRole != "AXApplication" {
                for sibling in childrenOf(parentElem) {
                    if CFEqual(sibling, elem) { continue }
                    if isTopContainer, let cf = compFrame, let sf = frameAttr(sibling) {
                        let verticalClose = sf.y >= cf.y - 120 && sf.y <= cf.y + cf.height + 90
                        let horizClose = sf.x >= cf.x - 120 && sf.x <= cf.x + cf.width + 120
                        if !(verticalClose && horizClose) { continue }
                    }
                    let sRole = stringAttr(sibling, kAXRoleAttribute) ?? ""
                    if sRole == "AXImage" || sRole == "AXFile" {
                        return true
                    }
                    let sLabel = ((stringAttr(sibling, kAXDescriptionAttribute) ?? "") + " " + (stringAttr(sibling, kAXTitleAttribute) ?? "")).lowercased()
                    if !sLabel.isEmpty && attachmentMarkers.contains(where: { sLabel.contains($0) }) {
                        return true
                    }
                    if !isTopContainer {
                        checkNode(sibling, depth: 6)
                        if found { return true }
                    }
                }
            }
        }
        return found
    }

    private static let forbiddenSidebarAncestorRoles: Set<String> = [
        "AXButton", "AXTextArea", "AXTextField", "AXComboBox", "AXSearchField",
        "AXCheckBox", "AXPopUpButton", "AXMenuButton", "AXMenuItem", "AXMenu",
        "AXMenuBar", "AXToolbar", "AXScrollBar", "AXImage",
    ]

    private static let forbiddenSidebarRowRoles: Set<String> = [
        "AXButton", "AXTextArea", "AXTextField", "AXComboBox", "AXSearchField",
        "AXCheckBox", "AXPopUpButton", "AXMenuButton", "AXMenuItem", "AXMenu",
        "AXMenuBar", "AXToolbar", "AXScrollBar", "AXImage", "AXWindow",
        "AXWebArea", "AXApplication", "AXStaticText",
    ]

    private static let sidebarContainerRoles: Set<String> = [
        "AXOutline", "AXList", "AXTable", "AXTabGroup",
    ]

    private static let sidebarSemanticSubroles: Set<String> = [
        "AXLandmarkNavigation", "AXOutline", "AXSourceList", "AXContentList",
    ]

    private static let sidebarRowRoles: Set<String> = [
        "AXRow", "AXOutlineRow", "AXCell", "AXTab", "AXLink", "AXRadioButton",
    ]

    private static let sidebarContainerKeywords: [String] = [
        "sidebar", "side-bar", "session-list", "session_list", "conversation-list",
        "conversation_list", "thread-list", "thread_list", "chat-list", "chat_list",
        "nav-list", "navigation", "source list", "侧边栏", "会话列表", "导航",
    ]

    private static let nonSidebarContainerKeywords: [String] = [
        "composer", "editor", "input", "toolbar", "footer", "message-list",
        "chat-messages", "actions", "prompt",
    ]

    struct VerifiedSidebarSessionRow {
        let elem: AXUIElement
        let pressTargets: [AXUIElement]
        let frame: RectDTO
    }

    struct IdentifiedSidebarRow {
        let row: VerifiedSidebarSessionRow
        let label: String
        let selected: Bool
    }

    struct OriginalSessionAnchor {
        let label: String
        let row: VerifiedSidebarSessionRow
        let matchedBySelection: Bool
        let matchedByWindowTitle: Bool
        let initialWindowTitle: String
        let initialWebTitle: String?
    }

    enum OriginalSessionResolution {
        case restorable(OriginalSessionAnchor)
        case unidentifiable(reason: String)
        case ambiguous(reason: String)
    }

    struct SessionSwitchReport: Codable, Equatable {
        let sessionSwitched: Bool
        let originalSessionLabel: String?
        let targetSessionLabel: String?
        let originalSessionRestored: Bool
        let restoreVerified: Bool
        let switchDecision: String
        let restoreDetail: String?

        static func none(
            targetSession: String?,
            decision: String = "not_needed",
            originalSession: String? = nil
        ) -> SessionSwitchReport {
            SessionSwitchReport(
                sessionSwitched: false,
                originalSessionLabel: originalSession,
                targetSessionLabel: targetSession,
                originalSessionRestored: false,
                restoreVerified: false,
                switchDecision: decision,
                restoreDetail: nil
            )
        }
    }

    struct BackgroundSendDetailedResult {
        let actionResult: ActionResultDTO
        let switchReport: SessionSwitchReport
    }

    enum SidebarSessionMatch {
        case unique(VerifiedSidebarSessionRow)
        case none
        case ambiguous(Int)
    }

    private enum CurrentSessionState {
        case matched
        case switchable(VerifiedSidebarSessionRow)
        case notMatched

        var isMatched: Bool {
            if case .matched = self { return true }
            return false
        }
    }

    private static let pidSessionLocksGuard = NSLock()
    private static var pidSessionLocks: [Int32: NSLock] = [:]

    private static func sessionLock(forPid pid: Int32) -> NSLock {
        pidSessionLocksGuard.lock()
        defer { pidSessionLocksGuard.unlock() }
        if let existing = pidSessionLocks[pid] {
            return existing
        }
        let created = NSLock()
        pidSessionLocks[pid] = created
        return created
    }

    /// 进程内按目标 PID 串行化后台投递与会话临时切回，防止并发多单互相切串。
    static func withPerPidSessionSwitchLock<T>(pid: Int32, _ body: () throws -> T) rethrows -> T {
        let lock = sessionLock(forPid: pid)
        lock.lock()
        defer { lock.unlock() }
        return try body()
    }

    private static func isTargetProvenInBackground(pid: Int32) -> Bool {
        guard let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier else {
            return false
        }
        return frontPid != pid
    }

    private static func normalizeSessionLabel(_ raw: String) -> String {
        raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .components(separatedBy: .whitespacesAndNewlines)
            .filter { !$0.isEmpty }
            .joined(separator: " ")
    }

    private static func labelsMatchExactly(_ candidate: String, _ wanted: String) -> Bool {
        let c = normalizeSessionLabel(candidate)
        let w = normalizeSessionLabel(wanted)
        guard !c.isEmpty, !w.isEmpty else { return false }
        return c.caseInsensitiveCompare(w) == .orderedSame
    }

    /// 精确核验窗口标题归属（允许完整相等或按常见窗口分隔符切分后的完整分段相等，禁止松散子串包含匹配）
    static func windowTitleMatchesSession(_ winTitle: String, sessionTitle: String) -> Bool {
        let wt = normalizeSessionLabel(winTitle)
        let sess = normalizeSessionLabel(sessionTitle)
        guard !wt.isEmpty, !sess.isEmpty else { return false }
        if wt.caseInsensitiveCompare(sess) == .orderedSame { return true }
        let wtLower = wt.lowercased()
        let sessLower = sess.lowercased()
        let separators = [" - ", " — ", " – ", " | ", " · "]
        for sep in separators {
            if wtLower.hasPrefix(sessLower + sep)
                || wtLower.hasSuffix(sep + sessLower)
                || wtLower.contains(sep + sessLower + sep) {
                return true
            }
        }
        return false
    }

    private static func parentOf(_ elem: AXUIElement) -> AXUIElement? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, kAXParentAttribute as CFString, &ref) == .success,
              let p = ref else {
            return nil
        }
        return (p as! AXUIElement)
    }

    private static func stringArrayAttr(_ elem: AXUIElement, _ attr: String) -> [String] {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, attr as CFString, &ref) == .success,
              let list = ref as? [String] else {
            return []
        }
        return list
    }

    private static func isDescendant(_ node: AXUIElement, of ancestor: AXUIElement, stopAt boundary: AXUIElement) -> Bool {
        var cur = parentOf(node)
        var hops = 0
        while let p = cur, hops < 24 {
            hops += 1
            if CFEqual(p, ancestor) { return true }
            if CFEqual(p, boundary) { return false }
            cur = parentOf(p)
        }
        return false
    }

    private static func hasForbiddenSidebarAncestor(_ elem: AXUIElement, stopAt root: AXUIElement) -> Bool {
        var cur = parentOf(elem)
        var hops = 0
        while let p = cur, hops < 32 {
            hops += 1
            if CFEqual(p, root) { return false }
            let role = stringAttr(p, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return true }
            cur = parentOf(p)
        }
        return false
    }

    private static func containsComposerInside(_ container: AXUIElement) -> Bool {
        var found = false
        var visited = 0
        func walk(_ node: AXUIElement, depth: Int) {
            guard !found, depth <= 16, visited < 600 else { return }
            visited += 1
            let role = stringAttr(node, kAXRoleAttribute) ?? ""
            if isEditableTextInput(node, role: role), let f = frameAttr(node), f.width >= 60, f.height >= 14 {
                let ph = ((stringAttr(node, "AXPlaceholderValue") ?? "") + " " + (stringAttr(node, kAXDescriptionAttribute) ?? "")).lowercased()
                let isSearch = ph.contains("search") || ph.contains("搜索") || ph.contains("filter")
                if !isSearch {
                    found = true
                    return
                }
            }
            for c in childrenOf(node) { walk(c, depth: depth + 1) }
        }
        walk(container, depth: 0)
        return found
    }

    private static func sidebarMaxRight(for winFrame: RectDTO?) -> Double? {
        guard let wf = winFrame else { return nil }
        return wf.x + min(440.0, max(300.0, wf.width * 0.48))
    }

    private static func isVerifiedSidebarContainer(_ elem: AXUIElement, winFrame: RectDTO?) -> Bool {
        let role = stringAttr(elem, kAXRoleAttribute) ?? ""
        guard !forbiddenSidebarAncestorRoles.contains(role) else { return false }
        let isRoleContainer = sidebarContainerRoles.contains(role)
        var isSemanticGroup = false
        if !isRoleContainer && (role == "AXGroup" || role == "AXScrollArea") {
            let subrole = stringAttr(elem, kAXSubroleAttribute) ?? ""
            if sidebarSemanticSubroles.contains(subrole) {
                isSemanticGroup = true
            } else {
                let meta = [
                    stringAttr(elem, kAXRoleDescriptionAttribute) ?? "",
                    stringAttr(elem, kAXDescriptionAttribute) ?? "",
                    stringAttr(elem, kAXTitleAttribute) ?? "",
                    stringAttr(elem, "AXDOMIdentifier") ?? "",
                    stringArrayAttr(elem, "AXDOMClassList").joined(separator: " "),
                ].joined(separator: " ").lowercased()
                if !meta.isEmpty
                    && sidebarContainerKeywords.contains(where: { meta.contains($0) })
                    && !nonSidebarContainerKeywords.contains(where: { meta.contains($0) }) {
                    isSemanticGroup = true
                }
            }
        }
        guard isRoleContainer || isSemanticGroup else { return false }
        guard let cf = frameAttr(elem), cf.width >= 40, cf.height >= 30 else { return false }
        if let wf = winFrame {
            let maxWidth = min(420.0, max(260.0, wf.width * 0.45))
            let maxRight = wf.x + min(440.0, max(300.0, wf.width * 0.48))
            guard cf.x <= wf.x + 120.0, cf.width <= maxWidth, cf.x + cf.width <= maxRight else { return false }
        }
        if containsComposerInside(elem) {
            return false
        }
        return true
    }

    private static func containsNestedRowChild(_ elem: AXUIElement) -> Bool {
        var found = false
        var visited = 0
        func walk(_ node: AXUIElement, depth: Int) {
            guard !found, depth <= 4, visited < 40 else { return }
            visited += 1
            for c in childrenOf(node) {
                let r = stringAttr(c, kAXRoleAttribute) ?? ""
                if sidebarRowRoles.contains(r) {
                    found = true
                    return
                }
                walk(c, depth: depth + 1)
            }
        }
        walk(elem, depth: 0)
        return found
    }

    private static func isCandidateSidebarRow(_ elem: AXUIElement, container: AXUIElement) -> Bool {
        let role = stringAttr(elem, kAXRoleAttribute) ?? ""
        guard !forbiddenSidebarRowRoles.contains(role) else { return false }
        guard boolAttr(elem, kAXEnabledAttribute) != false else { return false }
        if sidebarRowRoles.contains(role) { return true }
        if role == "AXGroup" {
            if containsNestedRowChild(elem) { return false }
            let subrole = stringAttr(elem, kAXSubroleAttribute) ?? ""
            if subrole == "AXOutlineRow" || subrole == "AXTableRow" || subrole == "AXTab" || subrole == "AXListItem" {
                return true
            }
            let roleDesc = (stringAttr(elem, kAXRoleDescriptionAttribute) ?? "").lowercased()
            if ["row", "outline row", "table row", "tab", "list item", "option"].contains(roleDesc) {
                return true
            }
        }
        return false
    }

    private static func extractSidebarRowLabel(_ row: AXUIElement) -> String {
        let ownTitle = normalizeSessionLabel(stringAttr(row, kAXTitleAttribute) ?? "")
        if !ownTitle.isEmpty {
            return ownTitle
        }
        let ownValue = normalizeSessionLabel(stringAttr(row, kAXValueAttribute) ?? "")
        if !ownValue.isEmpty {
            return ownValue
        }
        let ownDesc = normalizeSessionLabel(stringAttr(row, kAXDescriptionAttribute) ?? "")
        if !ownDesc.isEmpty {
            return ownDesc
        }

        // 行自身无文本时，仅读取非按钮/非输入/非子行的内部静态文本并完整拼接
        var tokens: [String] = []
        var visited = 0
        func collectTokens(_ node: AXUIElement, depth: Int) {
            guard depth <= 8, visited < 120 else { return }
            visited += 1
            let role = stringAttr(node, kAXRoleAttribute) ?? ""
            if depth > 0 {
                if forbiddenSidebarAncestorRoles.contains(role) || sidebarContainerRoles.contains(role) {
                    return
                }
                if role == "AXRow" || role == "AXOutlineRow" {
                    return
                }
                if role == "AXStaticText" {
                    let v = normalizeSessionLabel(stringAttr(node, kAXValueAttribute) ?? "")
                    let t = normalizeSessionLabel(stringAttr(node, kAXTitleAttribute) ?? "")
                    let text = !v.isEmpty ? v : t
                    if !text.isEmpty { tokens.append(text) }
                    return
                }
                if role == "AXLink" || role == "AXTab" || role == "AXCell" {
                    let t = normalizeSessionLabel(stringAttr(node, kAXTitleAttribute) ?? "")
                    let v = normalizeSessionLabel(stringAttr(node, kAXValueAttribute) ?? "")
                    let d = normalizeSessionLabel(stringAttr(node, kAXDescriptionAttribute) ?? "")
                    let direct = !t.isEmpty ? t : (!v.isEmpty ? v : d)
                    if !direct.isEmpty {
                        tokens.append(direct)
                        return
                    }
                }
            }
            for c in childrenOf(node) {
                collectTokens(c, depth: depth + 1)
            }
        }
        collectTokens(row, depth: 0)
        return normalizeSessionLabel(tokens.joined(separator: " "))
    }

    private static func sidebarRowMatchesExactly(_ row: AXUIElement, wanted: String) -> Bool {
        labelsMatchExactly(extractSidebarRowLabel(row), wanted)
    }

    private static func collectAllVerifiedSidebarRows(
        in win: AXUIElement,
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil
    ) -> (hasContainer: Bool, rows: [IdentifiedSidebarRow]) {
        let winFrame = frameAttr(win)
        let maxRight = sidebarMaxRight(for: winFrame)

        struct RawRow {
            let elem: AXUIElement
            let container: AXUIElement
            let frame: RectDTO
            let label: String
        }
        var hasContainer = false
        var rawRows: [RawRow] = []
        var visited = 0
        var aborted = false

        func checkControl() -> Bool {
            if aborted { return true }
            if (visited & 0x7F) == 0 {
                if let cancel = shouldCancel, cancel() { aborted = true; return true }
                if let dl = deadline, Date() >= dl { aborted = true; return true }
            }
            return false
        }

        func scanContainer(_ elem: AXUIElement, container: AXUIElement, containerFrame: RectDTO, depth: Int) {
            guard !aborted, depth <= 20, visited < 8000 else { return }
            visited += 1
            if checkControl() { return }
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return }
            if !CFEqual(elem, container),
               isCandidateSidebarRow(elem, container: container),
               let f = frameAttr(elem),
               f.width >= 20, f.width <= 420,
               f.height >= 10, f.height <= 90,
               f.x >= containerFrame.x - 4.0,
               f.x + f.width <= containerFrame.x + containerFrame.width + 8.0,
               !hasForbiddenSidebarAncestor(elem, stopAt: win) {
                rawRows.append(RawRow(elem: elem, container: container, frame: f, label: extractSidebarRowLabel(elem)))
            }
            for c in childrenOf(elem) {
                if aborted { return }
                scanContainer(c, container: container, containerFrame: containerFrame, depth: depth + 1)
            }
        }

        func findContainers(_ elem: AXUIElement, depth: Int) {
            guard !aborted, depth <= 32, visited < 8000 else { return }
            visited += 1
            if checkControl() { return }
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return }
            // 几何剪枝：完全位于左侧边栏区右侧的主消息流子树直接跳过，避免扫描数万个历史对话 DOM 节点
            if depth >= 2, let mr = maxRight, let ef = frameAttr(elem), ef.width > 0, ef.x > mr + 8.0 {
                return
            }
            if isVerifiedSidebarContainer(elem, winFrame: winFrame),
               let cf = frameAttr(elem) {
                hasContainer = true
                scanContainer(elem, container: elem, containerFrame: cf, depth: 0)
                return
            }
            for c in childrenOf(elem) {
                if aborted { return }
                findContainers(c, depth: depth + 1)
            }
        }

        findContainers(win, depth: 0)
        guard !aborted, hasContainer, !rawRows.isEmpty else { return (hasContainer, []) }

        var identified: [IdentifiedSidebarRow] = []
        for hit in rawRows {
            if rawRows.contains(where: { other in
                !CFEqual(other.elem, hit.elem)
                    && CFEqual(other.container, hit.container)
                    && isDescendant(hit.elem, of: other.elem, stopAt: hit.container)
            }) {
                continue
            }
            var targets: [AXUIElement] = [hit.elem]
            for sub in rawRows where !CFEqual(sub.elem, hit.elem)
                && CFEqual(sub.container, hit.container)
                && isDescendant(sub.elem, of: hit.elem, stopAt: hit.container) {
                if sub.label.isEmpty || (!hit.label.isEmpty && labelsMatchExactly(sub.label, hit.label)) {
                    if !targets.contains(where: { CFEqual($0, sub.elem) }) {
                        targets.append(sub.elem)
                    }
                }
            }
            if !identified.contains(where: { CFEqual($0.row.elem, hit.elem) }) {
                let verifiedRow = VerifiedSidebarSessionRow(elem: hit.elem, pressTargets: targets, frame: hit.frame)
                identified.append(IdentifiedSidebarRow(
                    row: verifiedRow,
                    label: hit.label,
                    selected: isSidebarRowSelected(verifiedRow)
                ))
            }
        }
        return (hasContainer, identified)
    }

    /// 识别当前窗口正在展示的原会话是否「身份唯一可识别且可自动恢复」：
    /// - 存在多个已选中侧栏行、选中行无标题、原会话名在侧栏同名歧义、选中行与窗口/主文档标题矛盾、
    ///   或当前停留在首页/未入侧栏页导致无法通过唯一侧栏行切回时，一律判为不可安全恢复，绝不擅自切走。
    static func identifyRestorableOriginalSession(
        in win: AXUIElement,
        excludingTarget targetSession: String
    ) -> OriginalSessionResolution {
        let scan = collectAllVerifiedSidebarRows(in: win)
        guard scan.hasContainer, !scan.rows.isEmpty else {
            return .unidentifiable(reason: "no_verified_sidebar")
        }
        let curWinTitle = stringAttr(win, kAXTitleAttribute) ?? ""
        let curWebTitle = primaryWebAreaTitle(in: win)
        let selectedRows = scan.rows.filter { $0.selected }
        let titleMatchedRows = scan.rows.filter {
            !$0.label.isEmpty && windowOrWebTitleMatchesSession(in: win, sessionTitle: $0.label)
        }

        if selectedRows.count > 1 {
            return .ambiguous(reason: "multiple_selected_sidebar_rows")
        }

        if let sel = selectedRows.first {
            guard !sel.label.isEmpty else {
                return .unidentifiable(reason: "selected_row_empty_label")
            }
            if labelsMatchExactly(sel.label, targetSession) {
                return .ambiguous(reason: "selected_row_matches_target")
            }
            guard case .unique(let uniqueOrigRow) = resolveUniqueSidebarSessionRow(in: win, sessionTitle: sel.label) else {
                return .ambiguous(reason: "original_session_label_ambiguous")
            }
            if titleMatchedRows.contains(where: { !labelsMatchExactly($0.label, sel.label) }) {
                return .ambiguous(reason: "selection_and_window_title_conflict")
            }
            let matchedTitle = windowOrWebTitleMatchesSession(in: win, sessionTitle: sel.label)
            return .restorable(OriginalSessionAnchor(
                label: sel.label,
                row: uniqueOrigRow,
                matchedBySelection: true,
                matchedByWindowTitle: matchedTitle,
                initialWindowTitle: curWinTitle,
                initialWebTitle: curWebTitle
            ))
        }

        if titleMatchedRows.isEmpty {
            return .unidentifiable(reason: "no_selected_or_title_matched_original_session")
        }
        if titleMatchedRows.count > 1 {
            return .ambiguous(reason: "multiple_title_matched_original_sessions")
        }
        let tm = titleMatchedRows[0]
        guard !tm.label.isEmpty else {
            return .unidentifiable(reason: "title_matched_row_empty_label")
        }
        if labelsMatchExactly(tm.label, targetSession) {
            return .ambiguous(reason: "title_matched_row_equals_target")
        }
        guard case .unique(let uniqueOrigRow) = resolveUniqueSidebarSessionRow(in: win, sessionTitle: tm.label) else {
            return .ambiguous(reason: "original_session_label_ambiguous")
        }
        return .restorable(OriginalSessionAnchor(
            label: tm.label,
            row: uniqueOrigRow,
            matchedBySelection: false,
            matchedByWindowTitle: true,
            initialWindowTitle: curWinTitle,
            initialWebTitle: curWebTitle
        ))
    }

    private static func resolveUniqueSidebarSessionRow(
        in win: AXUIElement,
        sessionTitle: String,
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil
    ) -> SidebarSessionMatch {
        let wanted = normalizeSessionLabel(sessionTitle)
        guard !wanted.isEmpty else { return .none }
        let winFrame = frameAttr(win)
        let maxRight = sidebarMaxRight(for: winFrame)

        struct RawHit {
            let elem: AXUIElement
            let container: AXUIElement
            let frame: RectDTO
        }
        var rawHits: [RawHit] = []
        var visited = 0
        var aborted = false

        func checkControl() -> Bool {
            if aborted { return true }
            if (visited & 0x7F) == 0 {
                if let cancel = shouldCancel, cancel() { aborted = true; return true }
                if let dl = deadline, Date() >= dl { aborted = true; return true }
            }
            return false
        }

        func scanContainer(_ elem: AXUIElement, container: AXUIElement, containerFrame: RectDTO, depth: Int) {
            guard !aborted, depth <= 20, visited < 8000 else { return }
            visited += 1
            if checkControl() { return }
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return }
            if !CFEqual(elem, container),
               isCandidateSidebarRow(elem, container: container),
               let f = frameAttr(elem),
               f.width >= 20, f.width <= 420,
               f.height >= 10, f.height <= 90,
               f.x >= containerFrame.x - 4.0,
               f.x + f.width <= containerFrame.x + containerFrame.width + 8.0,
               !hasForbiddenSidebarAncestor(elem, stopAt: win),
               sidebarRowMatchesExactly(elem, wanted: wanted) {
                rawHits.append(RawHit(elem: elem, container: container, frame: f))
            }
            for c in childrenOf(elem) {
                if aborted { return }
                scanContainer(c, container: container, containerFrame: containerFrame, depth: depth + 1)
            }
        }

        func findContainers(_ elem: AXUIElement, depth: Int) {
            guard !aborted, depth <= 32, visited < 8000 else { return }
            visited += 1
            if checkControl() { return }
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return }
            if depth >= 2, let mr = maxRight, let ef = frameAttr(elem), ef.width > 0, ef.x > mr + 8.0 {
                return
            }
            if isVerifiedSidebarContainer(elem, winFrame: winFrame),
               let cf = frameAttr(elem) {
                scanContainer(elem, container: elem, containerFrame: cf, depth: 0)
                return
            }
            for c in childrenOf(elem) {
                if aborted { return }
                findContainers(c, depth: depth + 1)
            }
        }

        findContainers(win, depth: 0)
        guard !aborted, !rawHits.isEmpty else { return .none }

        // 归并同属一条会话行的嵌套语义节点（如 AXRow -> AXCell -> AXLink），避免单行误报歧义；独立兄弟行保留为多条以触发歧义拒绝
        var merged: [VerifiedSidebarSessionRow] = []
        for hit in rawHits {
            if rawHits.contains(where: { other in
                !CFEqual(other.elem, hit.elem)
                    && CFEqual(other.container, hit.container)
                    && isDescendant(hit.elem, of: other.elem, stopAt: hit.container)
            }) {
                continue
            }
            var targets: [AXUIElement] = [hit.elem]
            for sub in rawHits where !CFEqual(sub.elem, hit.elem)
                && CFEqual(sub.container, hit.container)
                && isDescendant(sub.elem, of: hit.elem, stopAt: hit.container) {
                if !targets.contains(where: { CFEqual($0, sub.elem) }) {
                    targets.append(sub.elem)
                }
            }
            if !merged.contains(where: { CFEqual($0.elem, hit.elem) }) {
                merged.append(VerifiedSidebarSessionRow(elem: hit.elem, pressTargets: targets, frame: hit.frame))
            }
        }

        if merged.count == 1 {
            return .unique(merged[0])
        }
        return merged.isEmpty ? .none : .ambiguous(merged.count)
    }

    private static func isSidebarRowSelected(_ row: VerifiedSidebarSessionRow) -> Bool {
        for target in row.pressTargets {
            if boolAttr(target, kAXSelectedAttribute) == true { return true }
        }
        var found = false
        var visited = 0
        func checkInner(_ node: AXUIElement, depth: Int) {
            guard !found, depth <= 6, visited < 80 else { return }
            visited += 1
            let role = stringAttr(node, kAXRoleAttribute) ?? ""
            if depth > 0 {
                if forbiddenSidebarAncestorRoles.contains(role) || sidebarContainerRoles.contains(role) {
                    return
                }
                if role == "AXRow" || role == "AXOutlineRow" {
                    return
                }
                if sidebarRowRoles.contains(role) && boolAttr(node, kAXSelectedAttribute) == true {
                    found = true
                    return
                }
            }
            for c in childrenOf(node) { checkInner(c, depth: depth + 1) }
        }
        checkInner(row.elem, depth: 0)
        if found { return true }
        if let p = parentOf(row.elem) {
            let pRole = stringAttr(p, kAXRoleAttribute) ?? ""
            if (pRole == "AXRow" || pRole == "AXOutlineRow" || pRole == "AXTab")
                && boolAttr(p, kAXSelectedAttribute) == true {
                return true
            }
        }
        return false
    }

    private static func pressVerifiedSidebarRow(_ row: VerifiedSidebarSessionRow) -> Bool {
        // 只对已验证的非按钮会话行本身（及行内已验证的非按钮语义子项）执行 AXPress，绝不沿父链爬升
        for target in row.pressTargets {
            let role = stringAttr(target, kAXRoleAttribute) ?? ""
            guard !forbiddenSidebarRowRoles.contains(role) else { continue }
            if AXUIElementPerformAction(target, kAXPressAction as CFString) == .success {
                usleep(280_000)
                return true
            }
        }
        return false
    }

    private static func hasOtherSelectedRowInSidebar(in win: AXUIElement, excluding row: VerifiedSidebarSessionRow) -> Bool {
        let winFrame = frameAttr(win)
        let maxRight = sidebarMaxRight(for: winFrame)
        var foundOther = false
        var visited = 0

        func scan(_ elem: AXUIElement, container: AXUIElement, depth: Int) {
            guard !foundOther, depth <= 20, visited < 8000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return }
            if !CFEqual(elem, container),
               isCandidateSidebarRow(elem, container: container),
               boolAttr(elem, kAXSelectedAttribute) == true,
               !CFEqual(elem, row.elem),
               !row.pressTargets.contains(where: { CFEqual($0, elem) }),
               !isDescendant(elem, of: row.elem, stopAt: container),
               !isDescendant(row.elem, of: elem, stopAt: container) {
                foundOther = true
                return
            }
            for c in childrenOf(elem) { scan(c, container: container, depth: depth + 1) }
        }

        func findContainers(_ elem: AXUIElement, depth: Int) {
            guard !foundOther, depth <= 32, visited < 8000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if forbiddenSidebarAncestorRoles.contains(role) { return }
            if depth >= 2, let mr = maxRight, let ef = frameAttr(elem), ef.width > 0, ef.x > mr + 8.0 {
                return
            }
            if isVerifiedSidebarContainer(elem, winFrame: winFrame) {
                scan(elem, container: elem, depth: 0)
                return
            }
            for c in childrenOf(elem) { findContainers(c, depth: depth + 1) }
        }

        findContainers(win, depth: 0)
        return foundOther
    }

    private static func hasAnyDraftOrAttachment(in win: AXUIElement) -> Bool {
        var found = false
        var visited = 0
        func walk(_ elem: AXUIElement, depth: Int) {
            guard !found, depth <= 48, visited < 20000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if isEditableTextInput(elem, role: role) {
                if hasInitialTextDraft(elem) != false || hasComposerAttachments(elem) {
                    found = true
                    return
                }
            }
            for c in childrenOf(elem) { walk(c, depth: depth + 1) }
        }
        walk(win, depth: 0)
        return found
    }

    /// 读取 Electron/WebView 主文档 AXWebArea 的页面标题（如 ChatGPT/Codex Desktop 窗口标题固定为 "ChatGPT"，
    /// 真实当前活跃会话标题位于全窗主 AXWebArea 的 AXTitle）。仅接受主文档级 AXWebArea，绝不扫描侧栏或消息体。
    private static func primaryWebAreaTitle(in win: AXUIElement) -> String? {
        let winFrame = frameAttr(win)
        var bestTitle: String? = nil
        var visited = 0
        func walk(_ elem: AXUIElement, depth: Int) {
            guard bestTitle == nil, depth <= 14, visited < 600 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if role == "AXWebArea" {
                if let t = stringAttr(elem, kAXTitleAttribute)?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !t.isEmpty {
                    let isFullSize: Bool
                    if let wf = winFrame, let f = frameAttr(elem), wf.width > 0, wf.height > 0 {
                        isFullSize = f.width >= wf.width * 0.5 && f.height >= wf.height * 0.5
                    } else {
                        isFullSize = true
                    }
                    if isFullSize {
                        bestTitle = t
                        return
                    }
                }
            }
            for c in childrenOf(elem) {
                walk(c, depth: depth + 1)
            }
        }
        walk(win, depth: 0)
        return bestTitle
    }

    private static func windowOrWebTitleMatchesSession(in win: AXUIElement, sessionTitle: String) -> Bool {
        let wanted = normalizeSessionLabel(sessionTitle)
        guard !wanted.isEmpty else { return true }
        let curTitle = stringAttr(win, kAXTitleAttribute) ?? ""
        if windowTitleMatchesSession(curTitle, sessionTitle: wanted) {
            return true
        }
        if let webTitle = primaryWebAreaTitle(in: win), !webTitle.isEmpty,
           windowTitleMatchesSession(webTitle, sessionTitle: wanted) {
            return true
        }
        return false
    }

    /// 窗口标题子串过滤（兼容 Antigravity 将 AXWindow 标题截断到 25 字 + "..." 而完整标题保存在主 AXWebArea 的场景）
    private static func windowMatchesTitleFilter(in win: AXUIElement, filter: String) -> Bool {
        let clean = filter.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return true }
        let winTitle = stringAttr(win, kAXTitleAttribute) ?? ""
        if winTitle.localizedCaseInsensitiveContains(clean) {
            return true
        }
        if let webTitle = primaryWebAreaTitle(in: win), !webTitle.isEmpty,
           webTitle.localizedCaseInsensitiveContains(clean) {
            return true
        }
        return false
    }

    private static func currentSessionMatchState(in win: AXUIElement, sessionTitle: String) -> CurrentSessionState {
        let wanted = normalizeSessionLabel(sessionTitle)
        guard !wanted.isEmpty else { return .matched }
        let titleMatched = windowOrWebTitleMatchesSession(in: win, sessionTitle: wanted)

        switch resolveUniqueSidebarSessionRow(in: win, sessionTitle: wanted) {
        case .ambiguous:
            return .notMatched
        case .unique(let row):
            if isSidebarRowSelected(row) && !hasOtherSelectedRowInSidebar(in: win, excluding: row) {
                return .matched
            }
            if titleMatched && !hasOtherSelectedRowInSidebar(in: win, excluding: row) {
                return .matched
            }
            return .switchable(row)
        case .none:
            return titleMatched ? .matched : .notMatched
        }
    }

    /// 核验目标窗口与会话归属在动作过程中未被切换（拦截聚焦/写入/提交期间切窗或换会话）
    static func verifyTargetStillMatches(win: AXUIElement, windowTitle: String?, sessionTitle: String?) -> Bool {
        if let wf = windowTitle, !wf.isEmpty {
            if !windowMatchesTitleFilter(in: win, filter: wf) {
                return false
            }
        }
        if let sess = sessionTitle, !sess.isEmpty {
            return currentSessionMatchState(in: win, sessionTitle: sess).isMatched
        }
        return true
    }

    // MARK: - 三层富文本读回核验与提交/清理授权守卫（层 1 写中前缀显示差异 / 层 2 真实提交授权 / 层 3 noSubmit 严格无损清理）

    enum ReadbackAuthorization {
        enum Tier: String, Equatable {
            case midWritePrefix = "mid_write_prefix"
            case submitAuthorization = "submit_authorization"
            case strictCleanup = "strict_cleanup"
        }

        private enum Segment: Equatable {
            case text(String)
            case newlines(Int)
        }

        struct WriteEvidence: Equatable {
            var chunkedRichTextWrite: Bool = false
            var isRichTextComposer: Bool = false
            var maxObservedNewlinesBySlot: [Int: Int] = [:]
            var firstObservedStepBySlot: [Int: Int] = [:]
            var confirmedCollapsedSlots: [Int: Int] = [:]
            var sawNewlineShrinkage: Bool = false
            var sawNewlineExpansionBeyondExpected: Bool = false
            var sawWriteTimeSyntheticTrailingBreak: Bool = false
            var sawWriteTimeNoSyntheticTrailingBreak: Bool = false
            var sawWriteTimeEdgeCursorAnchor: Bool = false
            var nonEmptyWriteReads: Int = 0

            static let none = WriteEvidence()

            var hasConsistentWriteTimeTrailingBreak: Bool {
                chunkedRichTextWrite && sawWriteTimeSyntheticTrailingBreak && !sawWriteTimeNoSyntheticTrailingBreak
            }

            func canAuthorizeCollapsedSlot(_ slotIndex: Int, expectedCount: Int, observedCount: Int) -> Bool {
                guard chunkedRichTextWrite,
                      !sawNewlineShrinkage,
                      !sawNewlineExpansionBeyondExpected,
                      expectedCount >= 2,
                      observedCount >= 1,
                      observedCount < expectedCount else {
                    return false
                }
                guard let confirmedObs = confirmedCollapsedSlots[slotIndex],
                      confirmedObs == observedCount else {
                    return false
                }
                let maxSeen = maxObservedNewlinesBySlot[slotIndex] ?? 0
                return maxSeen <= observedCount
            }
        }

        struct MatchResult: Equatable {
            let matched: Bool
            let matchedContentUTF8Bytes: Int
            let exactRawUTF8: Bool
            let usedRichTextEquivalence: Bool
            let mismatchReason: String?
        }

        struct SettleOutcome: Equatable {
            let value: String?
            let matched: Bool
            let sawNonEmpty: Bool
            let sawUnreadable: Bool
            let attemptsUsed: Int
            let usedRichTextEquivalence: Bool
            let settledRawSnapshot: String?
            let mismatchReason: String?
        }

        struct ChunkedWriteOutcome: Equatable {
            let ok: Bool
            let detail: String?
            let sawText: Bool
            let prefixWrittenUTF16: Int
            let totalStepsPosted: Int
            let maxObservedContentBytes: Int
            let retryReadsCount: Int
            let backpressureWaitsCount: Int
            let usedRichTextEquivalence: Bool
            let beforeFirstWrite: Bool
            let evidence: WriteEvidence
        }

        static func normalizeLineEndings(_ text: String) -> String {
            text.replacingOccurrences(of: "\r\n", with: "\n")
                .replacingOccurrences(of: "\r", with: "\n")
        }

        private static func isCursorAnchorScalar(_ scalar: UnicodeScalar) -> Bool {
            scalar.value == 0x200B || scalar.value == 0xFEFF || scalar.value == 0x2060
        }

        /// 仅剥离文档极首与极尾的光标零宽锚点（U+200B / U+FEFF / U+2060），绝不剥离正文中间/行内零宽字符或 U+200D（ZWJ）。
        static func stripDocumentEdgeCursorAnchors(_ text: String) -> (stripped: String, hadEdgeAnchor: Bool) {
            let scalars = Array(text.unicodeScalars)
            var start = 0
            var end = scalars.count
            while start < end && isCursorAnchorScalar(scalars[start]) {
                start += 1
            }
            while end > start && isCursorAnchorScalar(scalars[end - 1]) {
                end -= 1
            }
            let hadEdge = (start > 0 || end < scalars.count)
            guard hadEdge else { return (text, false) }
            var out = String.UnicodeScalarView()
            out.reserveCapacity(end - start)
            for i in start..<end {
                out.append(scalars[i])
            }
            return (String(out), true)
        }

        /// 仅作用于 observed 的最小富文本归一化：
        /// - 仅剥离文档极首/极尾光标锚点，保留所有行内零宽字符；
        /// - 行内 NBSP (U+00A0) 1:1 映射为 ASCII 空格 (0x20)；
        /// - 当 collapseSingleNbspBlankLines=true 且多行时，仅将独占整行的单个 NBSP (`"\u{00A0}"`) 还原为空行 `""`（保留真实 0x20 空格草稿）。
        static func canonicalizeObserved(
            _ text: String,
            richText: Bool,
            collapseSingleNbspBlankLines: Bool = true
        ) -> (canonical: String, hadEdgeAnchor: Bool) {
            let lf = normalizeLineEndings(text)
            guard richText else { return (lf, false) }
            let edge = stripDocumentEdgeCursorAnchors(lf)
            let lines = edge.stripped.components(separatedBy: "\n")
            let normalizedLines = lines.map { line -> String in
                if collapseSingleNbspBlankLines && lines.count > 1 && line == "\u{00A0}" {
                    return ""
                }
                var out = String.UnicodeScalarView()
                out.reserveCapacity(line.unicodeScalars.count)
                for scalar in line.unicodeScalars {
                    if scalar.value == 0x00A0 {
                        out.append(UnicodeScalar(0x0020)!)
                    } else {
                        out.append(scalar)
                    }
                }
                return String(out)
            }
            return (normalizedLines.joined(separator: "\n"), edge.hadEdgeAnchor)
        }

        private static func tokenize(_ text: String) -> [Segment] {
            guard !text.isEmpty else { return [] }
            var segs: [Segment] = []
            var curText = ""
            var nlCount = 0

            func flushText() {
                if !curText.isEmpty {
                    segs.append(.text(curText))
                    curText = ""
                }
            }
            func flushNewlines() {
                if nlCount > 0 {
                    segs.append(.newlines(nlCount))
                    nlCount = 0
                }
            }

            for scalar in text.unicodeScalars {
                if scalar.value == 0x0A {
                    flushText()
                    nlCount += 1
                } else {
                    flushNewlines()
                    curText.unicodeScalars.append(scalar)
                }
            }
            flushText()
            flushNewlines()
            return segs
        }

        static func contentUTF8ByteCount(_ text: String, richText: Bool) -> Int {
            let canon = canonicalizeObserved(text, richText: richText).canonical
            if !richText {
                return canon.utf8.count
            }
            var total = 0
            for seg in tokenize(canon) {
                switch seg {
                case .text(let t): total += t.utf8.count
                case .newlines: total += 1
                }
            }
            return total
        }

        static func matchesExactRawSnapshot(liveRaw: String, settledRawSnapshot: String) -> Bool {
            normalizeLineEndings(liveRaw).utf8.elementsEqual(normalizeLineEndings(settledRawSnapshot).utf8)
        }

        private static func recordNewlineObservations(
            preSegs: [Segment],
            obsSegs: [Segment],
            stepIndex: Int,
            allowNewCollapseConfirmation: Bool,
            evidence: inout WriteEvidence
        ) {
            for idx in 0..<obsSegs.count {
                guard idx < preSegs.count,
                      case .newlines(let pk) = preSegs[idx],
                      case .newlines(let om) = obsSegs[idx] else {
                    continue
                }
                let prevMax = evidence.maxObservedNewlinesBySlot[idx] ?? 0
                if om < prevMax {
                    evidence.sawNewlineShrinkage = true
                    evidence.confirmedCollapsedSlots.removeValue(forKey: idx)
                    continue
                }
                if om > prevMax {
                    evidence.maxObservedNewlinesBySlot[idx] = om
                    if evidence.firstObservedStepBySlot[idx] == nil {
                        evidence.firstObservedStepBySlot[idx] = stepIndex
                    }
                }
                if om == pk {
                    evidence.confirmedCollapsedSlots.removeValue(forKey: idx)
                } else if allowNewCollapseConfirmation && pk >= 2 && om >= 1 && om < pk {
                    let maxNow = evidence.maxObservedNewlinesBySlot[idx] ?? om
                    if maxNow == om {
                        let hasFollowingText = (idx < obsSegs.count - 1)
                        let firstStep = evidence.firstObservedStepBySlot[idx] ?? stepIndex
                        let persistentAcrossSteps = (prevMax == om && stepIndex > firstStep)
                        if hasFollowingText || persistentAcrossSteps {
                            evidence.confirmedCollapsedSlots[idx] = om
                        }
                    }
                }
            }
        }

        private static func alignPrefixCandidate(
            preSegs: [Segment],
            obsSegs: [Segment],
            evidence: WriteEvidence,
            allowUnconfirmedCollapse: Bool
        ) -> (matched: Bool, matchedBytes: Int, reason: String?) {
            guard !obsSegs.isEmpty else { return (true, 0, nil) }
            guard obsSegs.count <= preSegs.count else {
                return (false, 0, "observed_exceeds_prefix_segments")
            }
            var matchedBytes = 0
            for idx in 0..<obsSegs.count {
                let isLast = (idx == obsSegs.count - 1)
                switch (preSegs[idx], obsSegs[idx]) {
                case (.text(let pt), .text(let ot)):
                    if isLast {
                        guard pt.utf8.starts(with: ot.utf8) else {
                            return (false, matchedBytes, "tail_segment_mismatch")
                        }
                        matchedBytes += ot.utf8.count
                    } else {
                        guard pt.utf8.elementsEqual(ot.utf8) else {
                            return (false, matchedBytes, "segment_mismatch_at_\(idx)")
                        }
                        matchedBytes += ot.utf8.count
                    }
                case (.newlines(let pk), .newlines(let om)):
                    if om > pk {
                        return (false, matchedBytes, "newline_run_exceeded_expected")
                    }
                    let prevMax = evidence.maxObservedNewlinesBySlot[idx] ?? 0
                    if om < prevMax {
                        return (false, matchedBytes, "newline_slot_shrunk_after_expansion")
                    }
                    if om < pk {
                        let isInternalCollapsedWithFollowingText = !isLast
                        if !allowUnconfirmedCollapse {
                            if isInternalCollapsedWithFollowingText && !evidence.canAuthorizeCollapsedSlot(idx, expectedCount: pk, observedCount: om) {
                                return (false, matchedBytes, "unverified_newline_collapse")
                            }
                            if isLast && !evidence.chunkedRichTextWrite && !evidence.canAuthorizeCollapsedSlot(idx, expectedCount: pk, observedCount: om) {
                                return (false, matchedBytes, "unverified_newline_collapse")
                            }
                        }
                    }
                    matchedBytes += 1
                default:
                    return (false, matchedBytes, "segment_kind_mismatch_at_\(idx)")
                }
            }
            return (true, matchedBytes, nil)
        }

        private static func stripOneTrailingSyntheticBreak(_ edgeStripped: String) -> String? {
            guard edgeStripped.hasSuffix("\n") else { return nil }
            let trimmed = String(edgeStripped.dropLast())
            return stripDocumentEdgeCursorAnchors(trimmed).stripped
        }

        /// 层 1：写中前缀等待显示差异核验（严禁内部空行比预期多，严禁行内零宽字符，严禁先展开后缩减）
        static func evaluatePrefix(
            expectedPrefix: String,
            observed: String,
            richText: Bool,
            stepIndex: Int,
            evidence: inout WriteEvidence,
            allowNewCollapseConfirmation: Bool = true
        ) -> MatchResult {
            let normExp = normalizeLineEndings(expectedPrefix)
            let normObs = normalizeLineEndings(observed)
            if normObs.isEmpty {
                return MatchResult(matched: true, matchedContentUTF8Bytes: 0, exactRawUTF8: true, usedRichTextEquivalence: false, mismatchReason: nil)
            }

            let preSegs = tokenize(normExp)

            // 1) 若编辑器在写中已持续在所有非空读回末尾附带单个合成 <br> `\n`，优先剥离该合成尾换行后再读真实槽位计数，
            //    避免 step "L0\n" + synthetic "\n" 误计为 2 个真实换行导致后续真折叠误报回缩。
            if richText && evidence.hasConsistentWriteTimeTrailingBreak && normObs.hasSuffix("\n") {
                let edge = stripDocumentEdgeCursorAnchors(normObs)
                if let withoutBreak = stripOneTrailingSyntheticBreak(edge.stripped) {
                    for collapseNbsp in [false, true] {
                        let canon = canonicalizeObserved(withoutBreak, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                        let obsSegs = tokenize(canon.canonical)
                        let aligned = alignPrefixCandidate(
                            preSegs: preSegs,
                            obsSegs: obsSegs,
                            evidence: evidence,
                            allowUnconfirmedCollapse: allowNewCollapseConfirmation
                        )
                        if aligned.matched {
                            evidence.nonEmptyWriteReads += 1
                            if edge.hadEdgeAnchor || canon.hadEdgeAnchor { evidence.sawWriteTimeEdgeCursorAnchor = true }
                            evidence.sawWriteTimeSyntheticTrailingBreak = true
                            recordNewlineObservations(
                                preSegs: preSegs,
                                obsSegs: obsSegs,
                                stepIndex: stepIndex,
                                allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                                evidence: &evidence
                            )
                            return MatchResult(
                                matched: true,
                                matchedContentUTF8Bytes: aligned.matchedBytes,
                                exactRawUTF8: false,
                                usedRichTextEquivalence: true,
                                mismatchReason: nil
                            )
                        }
                    }
                }
            }

            // 2) 严格原始 UTF-8 前缀匹配（仍需更新槽位最大值，以便捕获后续“先展开后缩减”删空行）
            if normExp.utf8.starts(with: normObs.utf8) {
                let obsSegs = tokenize(normObs)
                let aligned = alignPrefixCandidate(
                    preSegs: preSegs,
                    obsSegs: obsSegs,
                    evidence: evidence,
                    allowUnconfirmedCollapse: allowNewCollapseConfirmation
                )
                if aligned.matched {
                    evidence.nonEmptyWriteReads += 1
                    if !normExp.hasSuffix("\n") && !normObs.hasSuffix("\n") {
                        evidence.sawWriteTimeNoSyntheticTrailingBreak = true
                    }
                    recordNewlineObservations(
                        preSegs: preSegs,
                        obsSegs: obsSegs,
                        stepIndex: stepIndex,
                        allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                        evidence: &evidence
                    )
                    return MatchResult(
                        matched: true,
                        matchedContentUTF8Bytes: richText ? aligned.matchedBytes : normObs.utf8.count,
                        exactRawUTF8: true,
                        usedRichTextEquivalence: false,
                        mismatchReason: nil
                    )
                }
                return MatchResult(
                    matched: false,
                    matchedContentUTF8Bytes: aligned.matchedBytes,
                    exactRawUTF8: false,
                    usedRichTextEquivalence: false,
                    mismatchReason: aligned.reason
                )
            }

            guard richText else {
                return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: false, mismatchReason: "raw_utf8_prefix_mismatch")
            }

            let edge = stripDocumentEdgeCursorAnchors(normObs)
            if edge.stripped.isEmpty {
                evidence.sawWriteTimeEdgeCursorAnchor = true
                return MatchResult(matched: true, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: nil)
            }

            var lastReason = "rich_text_prefix_mismatch"
            var lastBytes = 0

            // 3) 不剥离合成尾换行：依次尝试保留单 NBSP 空格行与还原单 NBSP 空段落
            for collapseNbsp in [false, true] {
                let canon = canonicalizeObserved(edge.stripped, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                let obsSegs = tokenize(canon.canonical)
                let aligned = alignPrefixCandidate(
                    preSegs: preSegs,
                    obsSegs: obsSegs,
                    evidence: evidence,
                    allowUnconfirmedCollapse: allowNewCollapseConfirmation
                )
                if aligned.matched {
                    evidence.nonEmptyWriteReads += 1
                    if edge.hadEdgeAnchor || canon.hadEdgeAnchor { evidence.sawWriteTimeEdgeCursorAnchor = true }
                    if !normExp.hasSuffix("\n") && !edge.stripped.hasSuffix("\n") {
                        evidence.sawWriteTimeNoSyntheticTrailingBreak = true
                    }
                    recordNewlineObservations(
                        preSegs: preSegs,
                        obsSegs: obsSegs,
                        stepIndex: stepIndex,
                        allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                        evidence: &evidence
                    )
                    return MatchResult(
                        matched: true,
                        matchedContentUTF8Bytes: aligned.matchedBytes,
                        exactRawUTF8: false,
                        usedRichTextEquivalence: true,
                        mismatchReason: nil
                    )
                }
                if let r = aligned.reason { lastReason = r }
                lastBytes = max(lastBytes, aligned.matchedBytes)
            }

            // 4) 仅允许剥离至多 1 个合成 trailing <br> `\n`（绝不剥离 `\n\n`）：
            //    条件 A：expectedPrefix 不以 `\n` 结尾，且 edge.stripped 以单个 `\n`（非 `\n\n`）结尾；
            //    条件 B：edge.stripped 以 `"\u{00A0}\n"` 结尾（ProseMirror 空段落 `<p>&nbsp;</p>` 后附合成 `<br>`）；
            //    条件 C：edge.stripped 以文档边缘光标锚点 + 单个合成 `\n` 结尾（如 `...\u{2060}\n`），
            //            或剥离单个合成 `\n` 后 obsSegs 严格落后于 expectedPrefix 末尾换行（异步滞后在换行前正文段）。
            let endsWithSingleNewline = edge.stripped.hasSuffix("\n") && !edge.stripped.hasSuffix("\n\n")
            let endsWithAnchorThenNewline: Bool = {
                guard endsWithSingleNewline else { return false }
                let beforeNl = String(edge.stripped.dropLast())
                guard let lastScalar = beforeNl.unicodeScalars.last else { return false }
                return isCursorAnchorScalar(lastScalar)
            }()
            if endsWithSingleNewline, let withoutBreak = stripOneTrailingSyntheticBreak(edge.stripped) {
                let allowWithoutLagCheck = !normExp.hasSuffix("\n")
                    || edge.stripped.hasSuffix("\u{00A0}\n")
                    || endsWithAnchorThenNewline
                for collapseNbsp in [false, true] {
                    let canon = canonicalizeObserved(withoutBreak, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                    let obsSegs = tokenize(canon.canonical)
                    if !allowWithoutLagCheck && !(obsSegs.count < preSegs.count) {
                        continue
                    }
                    let aligned = alignPrefixCandidate(
                        preSegs: preSegs,
                        obsSegs: obsSegs,
                        evidence: evidence,
                        allowUnconfirmedCollapse: allowNewCollapseConfirmation
                    )
                    if aligned.matched {
                        evidence.nonEmptyWriteReads += 1
                        if edge.hadEdgeAnchor || canon.hadEdgeAnchor { evidence.sawWriteTimeEdgeCursorAnchor = true }
                        evidence.sawWriteTimeSyntheticTrailingBreak = true
                        recordNewlineObservations(
                            preSegs: preSegs,
                            obsSegs: obsSegs,
                            stepIndex: stepIndex,
                            allowNewCollapseConfirmation: allowNewCollapseConfirmation,
                            evidence: &evidence
                        )
                        return MatchResult(
                            matched: true,
                            matchedContentUTF8Bytes: aligned.matchedBytes,
                            exactRawUTF8: false,
                            usedRichTextEquivalence: true,
                            mismatchReason: nil
                        )
                    }
                    if let r = aligned.reason { lastReason = r }
                    lastBytes = max(lastBytes, aligned.matchedBytes)
                }
            }

            return MatchResult(
                matched: false,
                matchedContentUTF8Bytes: lastBytes,
                exactRawUTF8: false,
                usedRichTextEquivalence: true,
                mismatchReason: lastReason
            )
        }

        /// 层 2（真实提交授权）与层 3（noSubmit 严格无损清理授权）终态全文核验：
        /// - 严禁多添空行（observedCount > expectedCount）；
        /// - 严禁行内 U+200B/U+FEFF/U+2060（仅允许文档极首/极尾光标锚点）；
        /// - 严禁预期尾换行消失（绝不剥离 expSegs 末尾换行）；
        /// - 层 2 下内部空段折叠（observedCount < expectedCount）仅在拥有明确写中持续折叠证据（evidence.canAuthorizeCollapsedSlot）时放行；
        /// - 层 3（strictCleanup）绝不允许任何空段折叠或宽松等价；仅在严格原始 UTF-8 或已确证富文本编辑器无损 NBSP/持续合成尾 `<br>` 下放行。
        static func evaluateFull(
            expected: String,
            observed: String,
            richText: Bool,
            tier: Tier = .submitAuthorization,
            evidence: WriteEvidence = .none
        ) -> MatchResult {
            let normExp = normalizeLineEndings(expected)
            let normObs = normalizeLineEndings(observed)

            if normExp.utf8.elementsEqual(normObs.utf8) {
                if evidence.sawNewlineShrinkage || evidence.sawNewlineExpansionBeyondExpected {
                    return MatchResult(
                        matched: false,
                        matchedContentUTF8Bytes: 0,
                        exactRawUTF8: false,
                        usedRichTextEquivalence: false,
                        mismatchReason: evidence.sawNewlineShrinkage ? "newline_slot_shrunk_after_expansion" : "newline_run_exceeded_expected"
                    )
                }
                return MatchResult(
                    matched: true,
                    matchedContentUTF8Bytes: normObs.utf8.count,
                    exactRawUTF8: true,
                    usedRichTextEquivalence: false,
                    mismatchReason: nil
                )
            }

            guard richText else {
                return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: false, mismatchReason: "raw_utf8_mismatch")
            }
            if tier == .strictCleanup {
                guard evidence.chunkedRichTextWrite && evidence.isRichTextComposer else {
                    return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: false, mismatchReason: "strict_cleanup_requires_exact_utf8")
                }
            }
            if evidence.sawNewlineShrinkage {
                return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: "newline_slot_shrunk_after_expansion")
            }
            if evidence.sawNewlineExpansionBeyondExpected {
                return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: "newline_run_exceeded_expected")
            }

            let expSegs = tokenize(normExp)
            let edge = stripDocumentEdgeCursorAnchors(normObs)
            if tier == .strictCleanup && edge.hadEdgeAnchor && evidence.nonEmptyWriteReads > 0 && !evidence.sawWriteTimeEdgeCursorAnchor {
                return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: "unexpected_edge_cursor_anchor_in_cleanup")
            }

            func compareFullSegs(_ obsSegs: [Segment]) -> (matched: Bool, reason: String?) {
                guard expSegs.count == obsSegs.count else {
                    if let lastExp = expSegs.last, case .newlines = lastExp,
                       let lastObs = obsSegs.last, case .text = lastObs {
                        return (false, "trailing_newline_missing")
                    }
                    return (false, "segment_count_mismatch")
                }
                for idx in 0..<expSegs.count {
                    let isTrailing = (idx == expSegs.count - 1)
                    let isLeading = (idx == 0)
                    switch (expSegs[idx], obsSegs[idx]) {
                    case (.text(let et), .text(let ot)):
                        guard et.utf8.elementsEqual(ot.utf8) else {
                            return (false, "text_segment_mismatch_at_\(idx)")
                        }
                    case (.newlines(let ek), .newlines(let om)):
                        if om > ek {
                            return (false, "newline_run_exceeded_expected")
                        }
                        if om == ek {
                            continue
                        }
                        // om < ek：严禁尾部/首部换行丢失，层 3 严禁任何折叠，层 2 必须具备明确写中持续折叠证据
                        if isTrailing || isLeading {
                            return (false, "trailing_newline_missing")
                        }
                        if tier == .strictCleanup {
                            return (false, "strict_cleanup_forbids_newline_collapse")
                        }
                        guard evidence.canAuthorizeCollapsedSlot(idx, expectedCount: ek, observedCount: om) else {
                            return (false, "unverified_newline_collapse")
                        }
                    default:
                        return (false, "segment_kind_mismatch_at_\(idx)")
                    }
                }
                return (true, nil)
            }

            var lastReason = "rich_text_full_mismatch"
            for collapseNbsp in [false, true] {
                let canon = canonicalizeObserved(edge.stripped, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                let res = compareFullSegs(tokenize(canon.canonical))
                if res.matched {
                    return MatchResult(matched: true, matchedContentUTF8Bytes: contentUTF8ByteCount(canon.canonical, richText: true), exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: nil)
                }
                if let r = res.reason { lastReason = r }
            }

            // 仅当预期正文不以换行结尾（且在层 3 下须具备写中持续合成尾 <br> 证据）时，容忍末尾至多 1 个合成 trailing <br> `\n`；
            // 绝不反向吞掉预期末尾的任何换行符！
            let expEndsWithNewline = normExp.hasSuffix("\n")
            let allowSingleTrailingBreak: Bool = {
                if !expEndsWithNewline && edge.stripped.hasSuffix("\n") && !edge.stripped.hasSuffix("\n\n") {
                    if tier == .strictCleanup {
                        return evidence.hasConsistentWriteTimeTrailingBreak
                    }
                    return true
                }
                if expEndsWithNewline && edge.stripped.hasSuffix("\u{00A0}\n") {
                    if tier == .strictCleanup {
                        return evidence.hasConsistentWriteTimeTrailingBreak
                    }
                    return true
                }
                return false
            }()

            if allowSingleTrailingBreak, let withoutBreak = stripOneTrailingSyntheticBreak(edge.stripped) {
                for collapseNbsp in [false, true] {
                    let canon = canonicalizeObserved(withoutBreak, richText: true, collapseSingleNbspBlankLines: collapseNbsp)
                    let res = compareFullSegs(tokenize(canon.canonical))
                    if res.matched {
                        return MatchResult(matched: true, matchedContentUTF8Bytes: contentUTF8ByteCount(canon.canonical, richText: true), exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: nil)
                    }
                    if let r = res.reason { lastReason = r }
                }
            }

            return MatchResult(matched: false, matchedContentUTF8Bytes: 0, exactRawUTF8: false, usedRichTextEquivalence: true, mismatchReason: lastReason)
        }

        static func settleReadback(
            expected: String,
            richText: Bool,
            maxAttempts: Int = 5,
            intervalUs: UInt32 = 60_000,
            tier: Tier = .submitAuthorization,
            writeEvidence: WriteEvidence = .none,
            readText: () -> String?,
            contextIssue: () -> String? = { nil },
            sleepUs: (UInt32) -> Void = { usleep($0) }
        ) -> SettleOutcome {
            let normExpected = normalizeLineEndings(expected)
            let budget = DesktopActor.recommendedSettleAttempts(
                expectedUTF16Count: normExpected.utf16.count,
                baseAttempts: maxAttempts,
                richText: richText
            )
            let maxStagnantReads = max(5, maxAttempts)
            var lastVal: String? = nil
            var sawNonEmpty = false
            var sawUnreadable = false
            var maxMatchedBytes = 0
            var stagnantCount = 0
            var usedEquiv = false
            var attemptsUsed = 0
            var liveEvidence = writeEvidence

            for attempt in 0..<budget {
                if attempt > 0 {
                    sleepUs(intervalUs)
                    if contextIssue() != nil {
                        return SettleOutcome(
                            value: lastVal,
                            matched: false,
                            sawNonEmpty: sawNonEmpty,
                            sawUnreadable: sawUnreadable,
                            attemptsUsed: attemptsUsed,
                            usedRichTextEquivalence: usedEquiv,
                            settledRawSnapshot: nil,
                            mismatchReason: "context_issue"
                        )
                    }
                }
                attemptsUsed = attempt + 1
                let cur = readText().map { normalizeLineEndings($0) }
                if cur == nil {
                    sawUnreadable = true
                } else if let c = cur {
                    if c.isEmpty && sawNonEmpty {
                        return SettleOutcome(
                            value: c,
                            matched: false,
                            sawNonEmpty: true,
                            sawUnreadable: sawUnreadable,
                            attemptsUsed: attemptsUsed,
                            usedRichTextEquivalence: usedEquiv,
                            settledRawSnapshot: nil,
                            mismatchReason: "state_lost"
                        )
                    }
                    if !c.isEmpty {
                        sawNonEmpty = true
                        let full = evaluateFull(
                            expected: normExpected,
                            observed: c,
                            richText: richText,
                            tier: tier,
                            evidence: liveEvidence
                        )
                        if full.matched {
                            return SettleOutcome(
                                value: c,
                                matched: true,
                                sawNonEmpty: true,
                                sawUnreadable: sawUnreadable,
                                attemptsUsed: attemptsUsed,
                                usedRichTextEquivalence: usedEquiv || full.usedRichTextEquivalence,
                                settledRawSnapshot: c,
                                mismatchReason: nil
                            )
                        }
                        var probeEvidence = liveEvidence
                        let pref = evaluatePrefix(
                            expectedPrefix: normExpected,
                            observed: c,
                            richText: richText,
                            stepIndex: 100_000 + attempt,
                            evidence: &probeEvidence,
                            allowNewCollapseConfirmation: false
                        )
                        if pref.usedRichTextEquivalence {
                            usedEquiv = true
                        }
                        if !pref.matched || pref.matchedContentUTF8Bytes < maxMatchedBytes {
                            return SettleOutcome(
                                value: c,
                                matched: false,
                                sawNonEmpty: true,
                                sawUnreadable: sawUnreadable,
                                attemptsUsed: attemptsUsed,
                                usedRichTextEquivalence: usedEquiv,
                                settledRawSnapshot: nil,
                                mismatchReason: pref.mismatchReason ?? full.mismatchReason
                            )
                        }
                        // 收敛等待期间仅吸收已见最大换行槽位，绝不凭空新造折叠证据
                        liveEvidence.maxObservedNewlinesBySlot = probeEvidence.maxObservedNewlinesBySlot
                        if pref.matchedContentUTF8Bytes > maxMatchedBytes {
                            maxMatchedBytes = pref.matchedContentUTF8Bytes
                            stagnantCount = 0
                        } else {
                            stagnantCount += 1
                            if stagnantCount >= maxStagnantReads && attempt + 1 >= maxAttempts {
                                return SettleOutcome(
                                    value: c,
                                    matched: false,
                                    sawNonEmpty: true,
                                    sawUnreadable: sawUnreadable,
                                    attemptsUsed: attemptsUsed,
                                    usedRichTextEquivalence: usedEquiv,
                                    settledRawSnapshot: nil,
                                    mismatchReason: full.mismatchReason ?? "settle_stagnant"
                                )
                            }
                        }
                    }
                }
                lastVal = cur
            }

            return SettleOutcome(
                value: lastVal,
                matched: false,
                sawNonEmpty: sawNonEmpty,
                sawUnreadable: sawUnreadable,
                attemptsUsed: attemptsUsed,
                usedRichTextEquivalence: usedEquiv,
                settledRawSnapshot: nil,
                mismatchReason: "settle_exhausted"
            )
        }

        static func executeChunkedWriteAndVerify(
            expectedText: String,
            richText: Bool,
            isRichTextComposer: Bool,
            maxUTF16Units: Int = 16,
            hooks: DesktopActor.ChunkedWriteHooks
        ) -> ChunkedWriteOutcome {
            let normExpected = normalizeLineEndings(expectedText)
            let steps = SkyLightDriver.buildTypingSteps(normExpected, maxUTF16Units: maxUTF16Units)
            var prefix = ""
            var maxObservedContentBytes = 0
            var totalStepsPosted = 0
            var retryReadsCount = 0
            var backpressureWaitsCount = 0
            var usedEquiv = false
            var evidence = WriteEvidence(chunkedRichTextWrite: richText, isRichTextComposer: isRichTextComposer)

            func fail(_ detail: String?, beforeFirstWrite: Bool = false) -> ChunkedWriteOutcome {
                ChunkedWriteOutcome(
                    ok: false,
                    detail: detail,
                    sawText: maxObservedContentBytes > 0,
                    prefixWrittenUTF16: prefix.utf16.count,
                    totalStepsPosted: totalStepsPosted,
                    maxObservedContentBytes: maxObservedContentBytes,
                    retryReadsCount: retryReadsCount,
                    backpressureWaitsCount: backpressureWaitsCount,
                    usedRichTextEquivalence: usedEquiv,
                    beforeFirstWrite: beforeFirstWrite,
                    evidence: evidence
                )
            }

            for chunk in steps {
                var blocked: String? = nil
                func authorizeChunk() -> Bool {
                    if prefix.isEmpty {
                        blocked = hooks.preflight()
                        if blocked == nil && !hooks.isComposerFocused() {
                            blocked = "preflight_session_not_matched"
                        }
                    } else {
                        blocked = hooks.contextIssueAfterWrite()
                    }
                    return blocked == nil
                }

                let posted: Bool
                if chunk == "\n" {
                    posted = hooks.sendNewline(authorizeChunk)
                } else {
                    posted = hooks.sendChunk(chunk, authorizeChunk)
                }
                if let issue = blocked {
                    return fail(issue, beforeFirstWrite: prefix.isEmpty)
                }
                guard posted else {
                    return fail(prefix.isEmpty ? nil : "write_unverified_partial", beforeFirstWrite: prefix.isEmpty)
                }

                prefix += chunk
                totalStepsPosted += 1
                if prefix.utf8.count == normExpected.utf8.count {
                    break
                }

                guard var mid = hooks.readText(prefix).map({ normalizeLineEndings($0) }) else {
                    return fail("write_unverified_unreadable")
                }

                if chunk != "\n", !mid.isEmpty, mid.utf8.elementsEqual(chunk.utf8), mid.utf8.count < prefix.utf8.count,
                   !prefix.utf8.starts(with: mid.utf8) {
                    hooks.sleepUs(20_000)
                    retryReadsCount += 1
                    if let issue = hooks.contextIssueAfterWrite() {
                        return fail(issue)
                    }
                    guard let reread = hooks.readText(prefix).map({ normalizeLineEndings($0) }) else {
                        return fail("write_unverified_unreadable")
                    }
                    if reread.utf8.elementsEqual(mid.utf8) {
                        return fail("chunk_overwrite_detected")
                    }
                    mid = reread
                }

                if mid.isEmpty && maxObservedContentBytes > 0 {
                    if richText {
                        hooks.sleepUs(25_000)
                        retryReadsCount += 1
                        if let issue = hooks.contextIssueAfterWrite() {
                            return fail(issue)
                        }
                        guard let reread = hooks.readText(prefix).map({ normalizeLineEndings($0) }) else {
                            return fail("write_unverified_unreadable")
                        }
                        mid = reread
                    }
                    if mid.isEmpty {
                        return fail("write_unverified_state_lost")
                    }
                }

                var candidateEvidence = evidence
                var match = evaluatePrefix(
                    expectedPrefix: prefix,
                    observed: mid,
                    richText: richText,
                    stepIndex: totalStepsPosted,
                    evidence: &candidateEvidence
                )
                if (!match.matched || match.matchedContentUTF8Bytes < maxObservedContentBytes) && richText {
                    for _ in 0..<2 {
                        hooks.sleepUs(25_000)
                        retryReadsCount += 1
                        if let issue = hooks.contextIssueAfterWrite() {
                            return fail(issue)
                        }
                        guard let reread = hooks.readText(prefix).map({ normalizeLineEndings($0) }) else {
                            return fail("write_unverified_unreadable")
                        }
                        if reread.isEmpty && maxObservedContentBytes > 0 {
                            return fail("write_unverified_state_lost")
                        }
                        var retryEvidence = evidence
                        let retryMatch = evaluatePrefix(
                            expectedPrefix: prefix,
                            observed: reread,
                            richText: true,
                            stepIndex: totalStepsPosted,
                            evidence: &retryEvidence
                        )
                        match = retryMatch
                        candidateEvidence = retryEvidence
                        if retryMatch.matched && retryMatch.matchedContentUTF8Bytes >= maxObservedContentBytes {
                            break
                        }
                    }
                }

                guard match.matched, match.matchedContentUTF8Bytes >= maxObservedContentBytes else {
                    if match.mismatchReason == "newline_slot_shrunk_after_expansion" {
                        evidence.sawNewlineShrinkage = true
                    } else if match.mismatchReason == "newline_run_exceeded_expected" {
                        evidence.sawNewlineExpansionBeyondExpected = true
                    }
                    return fail("chunk_overwrite_detected")
                }
                evidence = candidateEvidence
                if match.usedRichTextEquivalence {
                    usedEquiv = true
                }
                maxObservedContentBytes = match.matchedContentUTF8Bytes

                if richText && maxObservedContentBytes > 0 {
                    let prefixContentBytes = contentUTF8ByteCount(prefix, richText: true)
                    let lagBytes = prefixContentBytes - maxObservedContentBytes
                    let needBackpressure = (lagBytes > 96) || (chunk == "\n" && lagBytes > 32)
                    if needBackpressure {
                        for _ in 0..<3 {
                            hooks.sleepUs(25_000)
                            backpressureWaitsCount += 1
                            if let issue = hooks.contextIssueAfterWrite() {
                                return fail(issue)
                            }
                            guard let refreshed = hooks.readText(prefix).map({ normalizeLineEndings($0) }) else {
                                return fail("write_unverified_unreadable")
                            }
                            if refreshed.isEmpty {
                                return fail("write_unverified_state_lost")
                            }
                            var bpEvidence = evidence
                            let bpMatch = evaluatePrefix(
                                expectedPrefix: prefix,
                                observed: refreshed,
                                richText: true,
                                stepIndex: totalStepsPosted,
                                evidence: &bpEvidence
                            )
                            guard bpMatch.matched, bpMatch.matchedContentUTF8Bytes >= maxObservedContentBytes else {
                                return fail("chunk_overwrite_detected")
                            }
                            evidence = bpEvidence
                            if bpMatch.usedRichTextEquivalence {
                                usedEquiv = true
                            }
                            maxObservedContentBytes = bpMatch.matchedContentUTF8Bytes
                            if prefixContentBytes - maxObservedContentBytes <= 48 {
                                break
                            }
                        }
                    }
                }
            }

            return ChunkedWriteOutcome(
                ok: true,
                detail: nil,
                sawText: maxObservedContentBytes > 0,
                prefixWrittenUTF16: prefix.utf16.count,
                totalStepsPosted: totalStepsPosted,
                maxObservedContentBytes: maxObservedContentBytes,
                retryReadsCount: retryReadsCount,
                backpressureWaitsCount: backpressureWaitsCount,
                usedRichTextEquivalence: usedEquiv,
                beforeFirstWrite: false,
                evidence: evidence
            )
        }
    }

    /// 异步回读收敛：持续轮询直到命中期望值或次数耗尽，并记录期间是否曾观测到非空或不可读（防 pid_nil_to_empty / 32→0→0 跨通道重发）
    static func settleReadComposerText(
        _ elem: AXUIElement,
        expected: String,
        maxAttempts: Int = 5,
        intervalUs: useconds_t = 60_000,
        richText: Bool = false,
        tier: ReadbackAuthorization.Tier = .submitAuthorization,
        writeEvidence: ReadbackAuthorization.WriteEvidence = .none,
        contextIssue: () -> String? = { nil }
    ) -> (value: String?, sawNonEmpty: Bool, sawUnreadable: Bool, matched: Bool) {
        let out = ReadbackAuthorization.settleReadback(
            expected: expected,
            richText: richText,
            maxAttempts: maxAttempts,
            intervalUs: intervalUs,
            tier: tier,
            writeEvidence: writeEvidence,
            readText: { readComposerText(elem) },
            contextIssue: contextIssue,
            sleepUs: { usleep($0) }
        )
        return (out.value, out.sawNonEmpty, out.sawUnreadable, out.matched)
    }

    /// 检查输入框是否存在包含纯空格草稿在内的任何非空内容（仅 "" 与 Lexical 空段落占位 "\n" 视为空）
    static func hasInitialTextDraft(_ elem: AXUIElement) -> Bool? {
        guard let cur = readComposerText(elem) else { return nil }
        if !cur.isEmpty { return true }
        if let rawTop = stringAttr(elem, kAXValueAttribute) {
            if !rawTop.isEmpty && rawTop != "\n" && rawTop != "\r\n" {
                return true
            }
        }
        return false
    }

    /// 失败诊断只含本次写入阶段、长度和固定原因码，不记录任何输入框正文。
    struct ReadbackFailure: Codable {
        enum Phase: String, Codable { case prefix, settle, authorize, afterSubmit }
        let phase: Phase
        let cause: String
        let postedUTF16: Int
        let topUTF16: Int?
        let paragraphCount: Int
    }

    typealias ComposerSnapshot = (
        merge: DesktopActor.ComposerReadbackEquivalence.ProjectionMergeResult,
        topRaw: String?,
        rawParagraphs: [String]
    )

    private static func isValidReceiptId(_ value: String) -> Bool {
        if value.hasPrefix("send-") {
            let suffix = String(value.dropFirst(5))
            return suffix.count == 12 && suffix.unicodeScalars.allSatisfy { sc in
                (sc.value >= 48 && sc.value <= 57) || (sc.value >= 97 && sc.value <= 102)
            }
        }
        return value.count == 32 && value.unicodeScalars.allSatisfy { sc in
            (sc.value >= 48 && sc.value <= 57) || (sc.value >= 97 && sc.value <= 102)
        }
    }

    /// Antigravity 的同段软换行只出现在顶层，子树是一个组内的两个文本叶子。
    /// 只接受本次派单的标记、空行和单行首段。任意叶子缺失、错位或多余都不能推测还原。
    private static func dispatchParagraphs(
        _ root: DesktopActor.ComposerReadbackEquivalence.RichTextAXNode, top: String,
        expectedWrite: String?, retractTask: String?
    ) -> [String]? {
        guard root.role == "AXTextArea", root.children.count == 1,
              let group = root.children.first, group.role == "AXGroup", group.children.count == 2,
              top.hasPrefix("[synapse:"), !top.contains("\r") else { return nil }
        let lines = top.components(separatedBy: "\n")
        guard lines.count == 3, lines[1].isEmpty, !lines[2].isEmpty,
              lines[0].count == 42, lines[0].hasSuffix("]") else { return nil }
        let task = String(lines[0].dropFirst(9).dropLast())
        guard task.count == 32, isValidReceiptId(task),
              (retractTask == task || expectedWrite?.utf8.elementsEqual(top.utf8) == true) else { return nil }
        for (leaf, line) in zip(group.children, [lines[0], lines[2]]) {
            guard leaf.role == "AXStaticText", leaf.children.isEmpty,
                  leaf.value?.utf8.elementsEqual(line.utf8) == true else { return nil }
        }
        return lines
    }

    /// 读取富文本输入框完整双投影快照（顶层 AXValue + 子节点段落树）。
    static func readComposerSnapshot(
        _ elem: AXUIElement,
        normalizeLineEndings shouldNormalize: Bool = true,
        expectedWrite: String? = nil,
        retractTask: String? = nil
    ) -> ComposerSnapshot {
        let topRaw = stringAttr(elem, kAXValueAttribute)
        let directChildren = childrenOf(elem)
        guard !directChildren.isEmpty else {
            let emptyRoot = DesktopActor.ComposerReadbackEquivalence.RichTextAXNode(
                role: stringAttr(elem, kAXRoleAttribute) ?? "",
                value: topRaw,
                title: nil,
                children: []
            )
            let merged = DesktopActor.ComposerReadbackEquivalence.resolveTopAndParagraphTree(
                topRaw: topRaw,
                root: emptyRoot,
                normalizeLineEndings: shouldNormalize
            )
            return (merged, topRaw, [])
        }

        var visited = 0
        func buildNode(_ node: AXUIElement, depth: Int) -> DesktopActor.ComposerReadbackEquivalence.RichTextAXNode {
            visited += 1
            let role = stringAttr(node, kAXRoleAttribute) ?? ""
            let val = stringAttr(node, kAXValueAttribute)
            let title = stringAttr(node, kAXTitleAttribute)
            var kids: [DesktopActor.ComposerReadbackEquivalence.RichTextAXNode] = []
            if depth < 12 && visited < 800 {
                for c in childrenOf(node) {
                    guard visited < 800 else { break }
                    kids.append(buildNode(c, depth: depth + 1))
                }
            }
            return DesktopActor.ComposerReadbackEquivalence.RichTextAXNode(
                role: role,
                value: val,
                title: title,
                children: kids
            )
        }

        let rootChildren = directChildren.map { buildNode($0, depth: 1) }
        let tree = DesktopActor.ComposerReadbackEquivalence.RichTextAXNode(
            role: stringAttr(elem, kAXRoleAttribute) ?? "",
            value: topRaw,
            title: nil,
            children: rootChildren
        )
        if let raw = topRaw, (expectedWrite != nil || retractTask != nil),
           let lines = dispatchParagraphs(tree, top: raw, expectedWrite: expectedWrite, retractTask: retractTask) {
            return (.resolved(raw), raw, lines)
        }
        let (_, rawParagraphs) = DesktopActor.ComposerReadbackEquivalence.extractRawParagraphs(
            tree,
            normalizeLineEndings: shouldNormalize
        )
        let merged = DesktopActor.ComposerReadbackEquivalence.resolveTopAndParagraphTree(
            topRaw: topRaw,
            root: tree,
            normalizeLineEndings: shouldNormalize,
            expectedWrite: expectedWrite
        )
        return (merged, topRaw, rawParagraphs)
    }

    /// 只对异步 DOM 矛盾做两次短暂复核。保留最后一次快照，便于区分不可读与投影不一致。
    private static func stableComposerSnapshot(_ elem: AXUIElement, expectedWrite: String? = nil) -> ComposerSnapshot {
        var snap = readComposerSnapshot(elem, expectedWrite: expectedWrite)
        for _ in 0..<2 {
            guard case .contradiction = snap.merge else { break }
            usleep(20_000)
            snap = readComposerSnapshot(elem, expectedWrite: expectedWrite)
        }
        return snap
    }

    static func readComposerText(_ elem: AXUIElement) -> String? {
        stableComposerSnapshot(elem).merge.resolvedText
    }

    static func checkDrafts(appName: String, pid: Int32, windowTitle: String?) -> DraftCheckDTO {
        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)
        var focusedRef: CFTypeRef?
        let focusedRole: String?
        if AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &focusedRef) == .success,
           let focused = focusedRef {
            focusedRole = stringAttr(focused as! AXUIElement, kAXRoleAttribute)
        } else {
            focusedRole = nil
        }

        var windowsRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
              let windows = windowsRef as? [AXUIElement] else {
            return DraftCheckDTO(ok: false, app: appName, pid: pid, focusedRole: focusedRole,
                                 textAreasFound: 0, nonEmptyInputs: [], allEmpty: true)
        }

        let targetWindows: [AXUIElement]
        if let filter = windowTitle, !filter.isEmpty {
            targetWindows = windows.filter { windowMatchesTitleFilter(in: $0, filter: filter) }
        } else {
            targetWindows = Array(windows.prefix(1))
        }

        var totalInputs = 0
        var nonEmpty: [InputSummaryDTO] = []
        var visited = 0

        func walk(_ elem: AXUIElement, depth: Int) {
            guard depth <= 48, visited < 20000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if isEditableTextInput(elem, role: role) {
                totalInputs += 1
                let val = readComposerText(elem)
                let isFocused = boolAttr(elem, kAXFocusedAttribute) ?? false
                if let text = val, !text.isEmpty {
                    nonEmpty.append(InputSummaryDTO(
                        role: role,
                        title: stringAttr(elem, kAXTitleAttribute),
                        placeholder: stringAttr(elem, "AXPlaceholderValue"),
                        length: text.count,
                        preview: truncate(text, limit: 80),
                        focused: isFocused,
                        frame: frameAttr(elem)
                    ))
                } else if val == nil {
                    // 顶层不可读时保守视为非空草稿，避免误覆写
                    nonEmpty.append(InputSummaryDTO(
                        role: role,
                        title: stringAttr(elem, kAXTitleAttribute),
                        placeholder: stringAttr(elem, "AXPlaceholderValue"),
                        length: -1,
                        preview: "<unreadable>",
                        focused: isFocused,
                        frame: frameAttr(elem)
                    ))
                } else if hasComposerAttachments(elem) {
                    // 存在附件或同级图片芯片时同样视为非空草稿
                    nonEmpty.append(InputSummaryDTO(
                        role: role,
                        title: stringAttr(elem, kAXTitleAttribute),
                        placeholder: stringAttr(elem, "AXPlaceholderValue"),
                        length: -2,
                        preview: "<attachments>",
                        focused: isFocused,
                        frame: frameAttr(elem)
                    ))
                }
            }
            for child in childrenOf(elem).reversed() {
                walk(child, depth: depth + 1)
            }
        }

        for w in targetWindows {
            walk(w, depth: 0)
        }

        return DraftCheckDTO(
            ok: true,
            app: appName,
            pid: pid,
            focusedRole: focusedRole,
            textAreasFound: totalInputs,
            nonEmptyInputs: nonEmpty,
            allEmpty: nonEmpty.isEmpty
        )
    }

    /// 后台选择单窗口多会话应用（如 ZCode）侧边栏中的目标会话，不激活窗口。
    /// 仅接受身份可验证、唯一且精确匹配的真实侧栏会话行，绝不按按钮、绝不模糊包含匹配、绝不沿祖先链任意 AXPress。
    @discardableResult
    static func selectSidebarSessionInBackground(win: AXUIElement, sessionTitle: String, allowClickFallback: Bool = false) -> Bool {
        let wanted = normalizeSessionLabel(sessionTitle)
        guard !wanted.isEmpty else { return false }
        guard case .unique(let row) = resolveUniqueSidebarSessionRow(in: win, sessionTitle: wanted) else {
            return false
        }
        if isSidebarRowSelected(row) {
            return true
        }
        let pressed = pressVerifiedSidebarRow(row)
        if pressed {
            if isSidebarRowSelected(row) || windowOrWebTitleMatchesSession(in: win, sessionTitle: wanted) {
                return true
            }
        }

        // 前台显式跳转模式（jump-session）：部分 Electron/React 侧边栏对 AXPress 返回成功但不触发路由切换，
        // 仅针对已验证唯一的真实侧栏行中心补一次真实点击，并再次核验切换结果
        if allowClickFallback {
            let cx = Double(row.frame.x) + Double(row.frame.width) / 2.0
            let cy = Double(row.frame.y) + Double(row.frame.height) / 2.0
            _ = DesktopActor.click(x: cx, y: cy, right: false, doubleClick: false)
            usleep(250_000)
            return isSidebarRowSelected(row) || windowOrWebTitleMatchesSession(in: win, sessionTitle: wanted)
        }
        return false
    }

    /// 专供受控冷启动（launch-app --wait-composer）使用：
    /// 新版会话保护规则下冷启动全程严格只读不代切会话（保持签名向后兼容），
    /// 仅确认目标原会话自身空输入框已就绪；若落在首页或其他会话则保持不动并安全返回 preflight_session_not_matched。
    static func prepareSessionComposerForColdStart(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String?,
        allowFlash: Bool,
        allowSidebarSwitch: Bool
    ) -> (ready: Bool, switched: Bool, detail: String) {
        _ = allowSidebarSwitch
        let dr = backgroundSend(
            appName: appName,
            pid: pid,
            windowTitle: windowTitle,
            sessionTitle: sessionTitle,
            text: "synapse_ready_probe",
            dryRun: true,
            allowFlash: allowFlash
        )
        if dr.ok {
            return (true, false, dr.detail ?? "dry_run_ready")
        }
        return (false, false, dr.detail ?? "composer_not_ready")
    }

    private enum ResolvedTargetWindow {
        case matched(win: AXUIElement, matchedViaSidebarFallback: Bool)
        case failed(detail: String, switchDecision: String)
    }

    /// 显式窗口与多窗口定位消歧：
    /// 安全区分「显式窗口滤条件指向目标会话本身、仅因当前停留在其他会话页而未命中标题（preflight_session_not_matched，可进入安全等待或后台临时切换）」
    /// 与「显式指定了无效/无关窗口标题（window_title_not_matched，不可等待）」及「多窗/同名歧义（ambiguous_window_title）」。
    private static func resolveTargetWindow(
        windows: [AXUIElement],
        windowTitle: String?,
        sessionTitle: String?
    ) -> ResolvedTargetWindow {
        if let filter = windowTitle, !filter.isEmpty {
            let matchedWins = windows.filter { windowMatchesTitleFilter(in: $0, filter: filter) }
            if matchedWins.count == 1 {
                return .matched(win: matchedWins[0], matchedViaSidebarFallback: false)
            }
            if matchedWins.count > 1 {
                return .failed(detail: "ambiguous_window_title", switchDecision: "blocked_ambiguous_window")
            }

            // 未直接命中窗口标题时：仅当显式 windowTitle 语义上对应目标 sessionTitle 本身，才进一步核查各窗口已验证侧栏，
            // 绝不把明显无关/无效窗口名（如 "NoSuchWorkspace"）误判为可等待的错会话。
            guard let sess = sessionTitle, !sess.isEmpty,
                  windowTitleMatchesSession(filter, sessionTitle: sess) else {
                return .failed(detail: "window_title_not_matched", switchDecision: "blocked_invalid_window")
            }

            var uniqueSidebarWins: [AXUIElement] = []
            var ambiguousSidebarWins: [AXUIElement] = []
            var sidebarCapableWins: [AXUIElement] = []
            for w in windows {
                switch resolveUniqueSidebarSessionRow(in: w, sessionTitle: sess) {
                case .unique:
                    uniqueSidebarWins.append(w)
                case .ambiguous:
                    ambiguousSidebarWins.append(w)
                case .none:
                    if collectAllVerifiedSidebarRows(in: w).hasContainer {
                        sidebarCapableWins.append(w)
                    }
                }
            }
            if !ambiguousSidebarWins.isEmpty || uniqueSidebarWins.count > 1 {
                return .failed(detail: "ambiguous_window_title", switchDecision: "blocked_target_ambiguous")
            }
            if uniqueSidebarWins.count == 1 {
                return .matched(win: uniqueSidebarWins[0], matchedViaSidebarFallback: true)
            }
            if sidebarCapableWins.count == 1 {
                // 单多会话宿主窗口当前在另一会话且目标行可能滚出可见侧栏：属「目标会话不在当前页」，返回可安全等待的 preflight_session_not_matched
                return .failed(detail: "preflight_session_not_matched", switchDecision: "blocked_target_not_found")
            }
            return .failed(detail: "window_title_not_matched", switchDecision: "blocked_invalid_window")
        }

        if let sess = sessionTitle, !sess.isEmpty, windows.count > 1 {
            // 未指定窗口过滤但有多个窗口且指定了会话标题：先按窗口标题/主文档 AXWebArea 标题精确唯一定位；
            // 若未命中（例如浮窗 + 当前停在另一会话的主聊天窗），再仅当恰好 1 个窗口的已验证侧栏唯一包含目标会话时定位该主窗。
            let matchedBySess = windows.filter { windowOrWebTitleMatchesSession(in: $0, sessionTitle: sess) }
            if matchedBySess.count == 1 {
                return .matched(win: matchedBySess[0], matchedViaSidebarFallback: false)
            }
            if matchedBySess.count > 1 {
                return .failed(detail: "ambiguous_window_title", switchDecision: "blocked_ambiguous_window")
            }
            var uniqueSidebarWins: [AXUIElement] = []
            var ambiguousSidebarWins: [AXUIElement] = []
            var sidebarCapableWins: [AXUIElement] = []
            for w in windows {
                switch resolveUniqueSidebarSessionRow(in: w, sessionTitle: sess) {
                case .unique:
                    uniqueSidebarWins.append(w)
                case .ambiguous:
                    ambiguousSidebarWins.append(w)
                case .none:
                    if collectAllVerifiedSidebarRows(in: w).hasContainer {
                        sidebarCapableWins.append(w)
                    }
                }
            }
            if !ambiguousSidebarWins.isEmpty || uniqueSidebarWins.count > 1 {
                return .failed(detail: "ambiguous_window_title", switchDecision: "blocked_ambiguous_window")
            }
            if uniqueSidebarWins.count == 1 {
                return .matched(win: uniqueSidebarWins[0], matchedViaSidebarFallback: true)
            }
            if sidebarCapableWins.count == 1 {
                return .failed(detail: "preflight_session_not_matched", switchDecision: "blocked_target_not_found")
            }
            return .failed(detail: "ambiguous_window_title", switchDecision: "blocked_ambiguous_window")
        }

        return .matched(win: windows[0], matchedViaSidebarFallback: false)
    }

    /// 无激活、无抬窗、无剪贴板后台切换指定唯一侧栏行并核验生效。
    /// 正向切往目标 B 时遵循取消/超时闸，且在 AXPress 未生效准备补发 SkyLight 点击前复核仍在预期原会话且无草稿/附件；
    /// 恢复切回原会话 A 时不因业务取消/超时跳过恢复，但任一步发现目标 App 转前台、出现第三会话或草稿/附件立即中止。
    private static func performBackgroundSidebarRowSwitch(
        pid: Int32,
        targetWin: AXUIElement,
        row: VerifiedSidebarSessionRow,
        wantedSession: String,
        expectedPreviousSession: String? = nil,
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil
    ) -> (switched: Bool, abortedByForeground: Bool, abortedByControl: Bool, abortedByThirdSession: Bool) {
        guard isTargetProvenInBackground(pid: pid) else {
            return (false, true, false, false)
        }
        if let cancel = shouldCancel, cancel() { return (false, false, true, false) }
        if let dl = deadline, Date() >= dl { return (false, false, true, false) }

        if pressVerifiedSidebarRow(row) {
            if currentSessionMatchState(in: targetWin, sessionTitle: wantedSession).isMatched {
                return (true, false, false, false)
            }
        }

        // AXPress 未切到目标时，在补发 SkyLight 点击前必须再次复核：未转前台、未切到第三会话 C、无草稿/附件、未取消/超时
        guard isTargetProvenInBackground(pid: pid) else {
            return (false, true, false, false)
        }
        if let cancel = shouldCancel, cancel() { return (false, false, true, false) }
        if let dl = deadline, Date() >= dl { return (false, false, true, false) }
        if let prev = expectedPreviousSession,
           !currentSessionMatchState(in: targetWin, sessionTitle: prev).isMatched {
            return (false, false, false, true)
        }
        if hasAnyDraftOrAttachment(in: targetWin) {
            return (false, false, false, true)
        }

        if SkyLightDriver.isAvailable, let wid = SkyLightDriver.windowID(of: targetWin) {
            let prevPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
            let prevWid = prevPid.flatMap { SkyLightDriver.frontWindowID(of: $0) }
            defer {
                if let pp = prevPid, pp != pid, NSWorkspace.shared.frontmostApplication?.processIdentifier == pp {
                    _ = SkyLightDriver.setAppActiveWithoutRaise(pid: pid, windowID: wid, active: false)
                    if let pw = prevWid { _ = SkyLightDriver.focusWindowWithoutRaise(pid: pp, windowID: pw) }
                }
            }
            if SkyLightDriver.focusWindowWithoutRaise(pid: pid, windowID: wid).ok {
                usleep(80_000)
                guard isTargetProvenInBackground(pid: pid) else {
                    return (false, true, false, false)
                }
                if let cancel = shouldCancel, cancel() { return (false, false, true, false) }
                if let dl = deadline, Date() >= dl { return (false, false, true, false) }
                if let prev = expectedPreviousSession,
                   !currentSessionMatchState(in: targetWin, sessionTitle: prev).isMatched {
                    return (false, false, false, true)
                }
                if hasAnyDraftOrAttachment(in: targetWin) {
                    return (false, false, false, true)
                }
                let cx = row.frame.x + row.frame.width * 0.5
                let cy = row.frame.y + row.frame.height * 0.5
                let origin = frameAttr(targetWin).map { CGPoint(x: $0.x, y: $0.y) }
                if SkyLightDriver.postClickToPid(pid: pid, windowID: wid, x: cx, y: cy, windowOrigin: origin) {
                    usleep(260_000)
                    if currentSessionMatchState(in: targetWin, sessionTitle: wantedSession).isMatched {
                        return (true, false, false, false)
                    }
                }
            }
        }
        return (false, !isTargetProvenInBackground(pid: pid), false, false)
    }

    private struct RestoreAttemptOutcome {
        let restored: Bool
        let verified: Bool
        let aborted: Bool
        let alreadyOnOriginal: Bool
        let detail: String
    }

    /// 切回原会话 A 前的独立复核与核验恢复：
    /// 一旦检测到目标 App 转前台、窗口隐藏/最小化、用户主动选了第三会话 C、出现用户输入/草稿/附件、
    /// 或原会话行已不可唯一解析，立即中止并安全止步，严禁把用户第三会话抢回 A 或覆盖草稿/附件。
    private static func restoreOriginalSessionAfterBackgroundSwitch(
        pid: Int32,
        targetWin: AXUIElement,
        original: OriginalSessionAnchor,
        targetSession: String,
        deliveryDetail: String
    ) -> RestoreAttemptOutcome {
        guard isTargetProvenInBackground(pid: pid) else {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_target_frontmost"
            )
        }
        if let runningApp = NSRunningApplication(processIdentifier: pid), runningApp.isHidden {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_window_hidden"
            )
        }
        if boolAttr(targetWin, kAXMinimizedAttribute) == true {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_window_minimized"
            )
        }

        // 若已经回到原会话 A（无须再次按压）且未转前台，直接核实完成
        if currentSessionMatchState(in: targetWin, sessionTitle: original.label).isMatched
            && !currentSessionMatchState(in: targetWin, sessionTitle: targetSession).isMatched {
            return RestoreAttemptOutcome(
                restored: true, verified: true, aborted: false, alreadyOnOriginal: true,
                detail: "already_on_original_session"
            )
        }

        // 若当前既不在目标 B 也不在原会话 A，说明用户或宿主已切至第三会话 C，严禁抢回 A！
        guard currentSessionMatchState(in: targetWin, sessionTitle: targetSession).isMatched else {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_third_session_selected"
            )
        }

        // 若投递期间观测到用户并发输入/切换/附件变化，或当前目标页存在任何草稿/残文/不可读状态/附件，立即安全止步
        let userInterferenceDetails: Set<String> = [
            "write_unverified_user_input_detected",
            "write_unverified_session_changed",
            "write_unverified_attachments_changed",
            "write_unverified_focus_changed",
            "write_unverified_selection_changed",
            "cleanup_aborted_content_changed",
        ]
        if userInterferenceDetails.contains(deliveryDetail) {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_user_interference"
            )
        }
        // 若目标 B 此前已成功清空（如 submit_unconfirmed_*_cleared / no_submit_verified），
        // 切回 A 前却突然出现草稿或附件，说明用户在 B 中开始新输入，必须立即止步不得抢回；
        // 反之，若 B 原本就有未触碰草稿/附件（preflight_draft_*）或无用户干预的写入失败（不盲删 B 中残文），
        // 只要目标宿主仍在后台且仍停在 B（用户未接手/未转前台/未选第三会话），应自动安全切回原会话 A 并核实恢复，
        // 既完整保护 B 的原有草稿/附件，也不让后台窗口滞留在非原会话 B。
        let allowRestoreWithExistingBContent: Set<String> = [
            "preflight_draft_not_empty",
            "preflight_draft_has_attachments",
            "text_truncated_or_mismatch",
            "chunk_overwrite_detected",
            "write_unverified_partial",
            "write_unverified_empty",
            "write_unverified_unreadable",
            "write_unverified_state_lost",
            "write_unverified_submit_key",
        ]
        if !allowRestoreWithExistingBContent.contains(deliveryDetail) && hasAnyDraftOrAttachment(in: targetWin) {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_draft_or_attachment_present"
            )
        }

        // 重新从实时 AX 树唯一解析原会话 A 的侧栏行（兼容 Electron/React DOM 切页重建）
        guard case .unique(let freshOrigRow) = resolveUniqueSidebarSessionRow(in: targetWin, sessionTitle: original.label) else {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_original_row_unavailable"
            )
        }

        let sw = performBackgroundSidebarRowSwitch(
            pid: pid,
            targetWin: targetWin,
            row: freshOrigRow,
            wantedSession: original.label,
            expectedPreviousSession: targetSession,
            deadline: nil,
            shouldCancel: nil
        )
        if sw.abortedByForeground {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_target_frontmost"
            )
        }
        if sw.abortedByThirdSession {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: true, alreadyOnOriginal: false,
                detail: "restore_aborted_third_session_selected"
            )
        }
        guard sw.switched else {
            return RestoreAttemptOutcome(
                restored: false, verified: false, aborted: false, alreadyOnOriginal: false,
                detail: "restore_switch_failed"
            )
        }

        // 二次核实原会话 A 已真正恢复且目标 B 不再选中，且目标 App 仍未抢占前台
        let origMatched = currentSessionMatchState(in: targetWin, sessionTitle: original.label).isMatched
        let targetStillMatched = currentSessionMatchState(in: targetWin, sessionTitle: targetSession).isMatched
        let stillBg = isTargetProvenInBackground(pid: pid)
        if origMatched && !targetStillMatched && stillBg {
            return RestoreAttemptOutcome(
                restored: true, verified: true, aborted: false, alreadyOnOriginal: false,
                detail: "restored_verified"
            )
        }
        return RestoreAttemptOutcome(
            restored: false, verified: false, aborted: false, alreadyOnOriginal: false,
            detail: stillBg ? "restore_not_confirmed" : "restore_focus_stolen"
        )
    }

    /// 可测试注入的 HID 硬件输入计数器与空闲秒数读取器（生产态直读系统 HID，决定写/提期间是否检测到用户键鼠动作）
    static var hidInputCounterProvider: () -> (UInt32, UInt32) = {
        let keys = CGEventSource.counterForEventType(.hidSystemState, eventType: .keyDown)
        let clicks = CGEventSource.counterForEventType(.hidSystemState, eventType: .leftMouseDown)
        return (keys, clicks)
    }
    static var idleSecondsProvider: () -> Double = {
        let anyKey = CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: .keyDown)
        let anyMouse = CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: .leftMouseDown)
        return min(anyKey, anyMouse)
    }

    /// 智能后台发送（向后兼容入口）：内部委托 backgroundSendDetailed 执行完整的前台禁切 + 后台可恢复临时切换与核验恢复。
    static func backgroundSend(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String? = nil,
        text: String,
        dryRun: Bool = false,
        allowFlash: Bool = false,
        noSubmit: Bool = false,
        minIdleSeconds: Double = 0.0,
        strictAtomic: Bool = false
    ) -> ActionResultDTO {
        backgroundSendDetailed(
            appName: appName,
            pid: pid,
            windowTitle: windowTitle,
            sessionTitle: sessionTitle,
            text: text,
            dryRun: dryRun,
            allowFlash: allowFlash,
            noSubmit: noSubmit,
            minIdleSeconds: minIdleSeconds,
            strictAtomic: strictAtomic
        ).actionResult
    }

    /// 带结构化会话切换/恢复证据与按 PID 串行保护的完整后台发送引擎：
    /// - 前台目标宿主绝不自动切会话，直接安全退避等待（preflight_session_not_matched）；
    /// - 后台目标宿主仅在「不激活、不打扰、不抢焦点、不碰剪贴板、当前与目标均无草稿/附件、目标侧栏行唯一可信、
    ///   且原会话身份唯一可识别并可自动恢复」全部前提同时满足时，暂时切往目标会话 B，投递并在切回前复核后自动恢复原会话 A 并核实恢复；
    /// - 切往 B 前、写前、写中、切回 A 前每一步均重新复核，一旦发现用户接手、目标转前台、主动选第三会话 C 或出现输入/草稿/附件立即中止。
    /// 纯 Foundation 实现的标准 FIPS 180-4 SHA-256（零 CryptoKit 外部依赖，便于纯内存决策测试套件直接编译生产源码）。
    static func sha256Hex(_ text: String) -> String {
        let k: [UInt32] = [
            0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
            0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
            0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
            0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
            0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
            0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
            0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
            0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
        ]
        var msg = Array(text.utf8)
        let bitLen = UInt64(msg.count) * 8
        msg.append(0x80)
        while (msg.count % 64) != 56 { msg.append(0) }
        for shift in stride(from: 56, through: 0, by: -8) {
            msg.append(UInt8((bitLen >> UInt64(shift)) & 0xff))
        }
        var h0: UInt32 = 0x6a09e667, h1: UInt32 = 0xbb67ae85, h2: UInt32 = 0x3c6ef372, h3: UInt32 = 0xa54ff53a
        var h4: UInt32 = 0x510e527f, h5: UInt32 = 0x9b05688c, h6: UInt32 = 0x1f83d9ab, h7: UInt32 = 0x5be0cd19
        func rotr(_ x: UInt32, _ n: UInt32) -> UInt32 { (x >> n) | (x << (32 - n)) }
        var w = [UInt32](repeating: 0, count: 64)
        for chunkStart in stride(from: 0, to: msg.count, by: 64) {
            for i in 0..<16 {
                let b = chunkStart + i * 4
                w[i] = (UInt32(msg[b]) << 24) | (UInt32(msg[b + 1]) << 16) | (UInt32(msg[b + 2]) << 8) | UInt32(msg[b + 3])
            }
            for i in 16..<64 {
                let s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3)
                let s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10)
                w[i] = w[i - 16] &+ s0 &+ w[i - 7] &+ s1
            }
            var a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7
            for i in 0..<64 {
                let s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
                let ch = (e & f) ^ ((~e) & g)
                let t1 = h &+ s1 &+ ch &+ k[i] &+ w[i]
                let s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
                let maj = (a & b) ^ (a & c) ^ (b & c)
                let t2 = s0 &+ maj
                h = g; g = f; f = e; e = d &+ t1
                d = c; c = b; b = a; a = t1 &+ t2
            }
            h0 = h0 &+ a; h1 = h1 &+ b; h2 = h2 &+ c; h3 = h3 &+ d
            h4 = h4 &+ e; h5 = h5 &+ f; h6 = h6 &+ g; h7 = h7 &+ h
        }
        return [h0, h1, h2, h3, h4, h5, h6, h7].map { String(format: "%08x", $0) }.joined()
    }

    // ChatGPT 桌面端提交时可能销毁编辑器。只保存写入前的用户标题节点，不保存历史正文。
    // 对照原列表中唯一追加的用户气泡。这个显示投影不能替代原会话存储的完整正文校验。
    private static func isChatUserHeading(_ node: AXUIElement) -> Bool {
        guard let title = stringAttr(node, kAXTitleAttribute) else { return false }
        return ["你说：", "你说:", "You said:", "You said"].contains(title)
    }

    private static func appendedUserTurn(previous: [AXUIElement], current: [AXUIElement],
                                         text: String) -> AXUIElement? {
        // collect 按子节点逆序访问。要求整组旧标题身份与顺序保持，拒绝换页、截断或多条新增。
        guard let last = previous.first, current.count == previous.count + 1,
              current.dropFirst().elementsEqual(previous, by: { CFEqual($0, $1) }),
              let heading = current.first, !previous.contains(where: { CFEqual($0, heading) }),
              let list = parentOf(last), let owner = parentOf(heading), CFEqual(owner, list) else { return nil }
        let rows = childrenOf(list)
        guard let index = rows.firstIndex(where: { CFEqual($0, heading) }),
              rows.prefix(index).contains(where: { CFEqual($0, last) }), index + 1 < rows.count,
              stringAttr(rows[index+1], kAXRoleAttribute) == "AXGroup" else { return nil }
        var remaining = 1024, fragments: [String] = []
        func read(_ node: AXUIElement, depth: Int) -> Bool {
            remaining -= 1
            guard depth <= 12, remaining >= 0 else { return false }
            switch stringAttr(node, kAXRoleAttribute) {
            case "AXStaticText":
                guard let value = stringAttr(node, kAXValueAttribute) else { return false }
                fragments.append(value)
                return true
            case "AXGroup":
                let children = childrenOf(node)
                return !children.isEmpty && children.allSatisfy { read($0, depth: depth+1) }
            case "AXButton":
                // 长消息的“显示更多”不属于正文，绝不点击。
                return depth == 1
            default: return false
            }
        }
        guard read(rows[index+1], depth: 0), !fragments.isEmpty else { return nil }
        // 段间换行只体现在 AX 布局中，空段保留一个 LF。空格、标点、缩进均逐字节比较。
        let projected = text.components(separatedBy: "\n").map { $0.isEmpty ? "\n" : $0 }.joined()
        return fragments.joined().utf8.elementsEqual(projected.utf8) ? heading : nil
    }

    /// 原子落盘 Synapse 原生侧提交归属证明（权限 0600，O_NOFOLLOW + fsync + rename）：
    /// 仅在原生引擎确凿执行了提交按键/按钮并观测到输入框清空时写入 `submitObserved=true`，
    /// 用于在客户端超时（bg_send_timeout）或 socket 答复丢失（rpc_response_lost）后，
    /// 向 Python 只读恢复路径提供本方真实提交证据（绝不以目标实收替代我方提交证明，亦绝不篡改未提交记录）。
    @discardableResult
    static func writeNativeSubmitProofAtomically(
        path: String?,
        attemptId: String?,
        expectedText: String,
        appName: String,
        pid: Int32,
        sessionTitle: String?,
        transport: String,
        submitObserved: Bool,
        submitDetail: String,
        switchReport: SessionSwitchReport?,
        witnessedUserTurn: Bool = false
    ) -> Bool {
        guard let proofPath = path, !proofPath.isEmpty else { return false }
        let sha = sha256Hex(expectedText)
        let normSha = sha256Hex(normalizeComposerText(expectedText))
        var obj: [String: Any] = [
            "version": 1,
            "attemptId": attemptId ?? "",
            "expectedSha256": sha,
            "normalizedSha256": normSha,
            "app": appName,
            "pid": Int(pid),
            "transport": transport,
            "submitObserved": submitObserved,
            "submitDetail": submitDetail,
            "submittedAt": round(Date().timeIntervalSince1970 * 1000.0) / 1000.0,
            "daemonPid": Int(ProcessInfo.processInfo.processIdentifier),
        ]
        if witnessedUserTurn { obj["confirmation"] = "appended_user_turn_and_empty_editor" }
        if let s = sessionTitle, !s.isEmpty {
            obj["sessionTitle"] = s
        }
        if let rep = switchReport {
            obj["restoreStatus"] = "done"
            obj["sessionSwitched"] = rep.sessionSwitched
            obj["originalSessionRestored"] = rep.originalSessionRestored
            obj["restoreVerified"] = rep.restoreVerified
            obj["switchDecision"] = rep.switchDecision
            if let orig = rep.originalSessionLabel { obj["originalSessionLabel"] = orig }
            if let rdet = rep.restoreDetail { obj["restoreDetail"] = rdet }
        } else {
            obj["restoreStatus"] = "pending"
        }
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) else {
            return false
        }
        var bytes = data
        bytes.append(0x0A)
        let dir = (proofPath as NSString).deletingLastPathComponent
        guard !dir.isEmpty else { return false }
        let tmpPath = "\(proofPath).tmp.\(ProcessInfo.processInfo.processIdentifier).\(UUID().uuidString.prefix(8))"
        let fd = open(tmpPath, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return false }
        var ok = true
        bytes.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { ok = false; return }
            var written = 0
            while written < bytes.count {
                let n = write(fd, base.advanced(by: written), bytes.count - written)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { ok = false; break }
                written += n
            }
        }
        if ok {
            _ = fchmod(fd, 0o600)
            _ = fsync(fd)
        }
        close(fd)
        if !ok {
            unlink(tmpPath)
            return false
        }
        if rename(tmpPath, proofPath) != 0 {
            unlink(tmpPath)
            return false
        }
        return true
    }

    static func backgroundSendDetailed(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String? = nil,
        text: String,
        dryRun: Bool = false,
        allowFlash: Bool = false,
        noSubmit: Bool = false,
        minIdleSeconds: Double = 0.0,
        strictAtomic: Bool = false,
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil,
        attemptId: String? = nil,
        submitProofFile: String? = nil
    ) -> BackgroundSendDetailedResult {
        return withPerPidSessionSwitchLock(pid: pid) {
            func earlyFail(_ detail: String, decision: String, originalSession: String? = nil) -> BackgroundSendDetailedResult {
                BackgroundSendDetailedResult(
                    actionResult: ActionResultDTO(ok: false, action: "bg-send", detail: detail, app: appName, pid: pid, path: nil),
                    switchReport: SessionSwitchReport.none(targetSession: sessionTitle, decision: decision, originalSession: originalSession)
                )
            }

            if !dryRun {
                if let cancel = shouldCancel, cancel() {
                    return earlyFail("preflight_cancelled", decision: "blocked_cancelled_or_timeout")
                }
                if let dl = deadline, Date() >= dl {
                    return earlyFail("preflight_timeout", decision: "blocked_cancelled_or_timeout")
                }
            }

            // 仅当目标 App 本身处于前台时才用全局键鼠空闲门槛避让用户；
            // 用户正在操作其他前台应用时，后台目标绝不因全局 idle 被误拦截。
            let targetIsFrontmostBefore = (NSWorkspace.shared.frontmostApplication?.processIdentifier == pid)
            if !dryRun && minIdleSeconds > 0 && targetIsFrontmostBefore && idleSecondsProvider() < minIdleSeconds {
                return earlyFail("deferred_busy", decision: "not_needed")
            }
            let appElem = AXUIElementCreateApplication(pid)
            ensureElectronAccessibility(appElem: appElem)

            var wasHiddenOrMinimized = false
            if let runningApp = NSRunningApplication(processIdentifier: pid), runningApp.isHidden {
                wasHiddenOrMinimized = true
                if !allowFlash {
                    return earlyFail("preflight_window_hidden_no_flash", decision: "blocked_hidden_or_minimized")
                }
                if !dryRun && allowFlash {
                    runningApp.unhide()
                    usleep(220_000)
                }
            }

            var windowsRef: CFTypeRef?
            guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
                  let windows = windowsRef as? [AXUIElement], !windows.isEmpty else {
                return earlyFail("no_ax_windows", decision: "not_needed")
            }

            let targetWin: AXUIElement
            let matchedViaSidebarFallback: Bool
            switch resolveTargetWindow(windows: windows, windowTitle: windowTitle, sessionTitle: sessionTitle) {
            case .matched(let win, let viaFallback):
                targetWin = win
                matchedViaSidebarFallback = viaFallback
            case .failed(let det, let dec):
                return earlyFail(det, decision: dec)
            }

            // 最小化窗口处理：严格禁切窗（!allowFlash）在 dryRun 与实发阶段一律写前退避，绝不主动取消最小化；
            // 仅当显式允许微闪（allowFlash）且非 dryRun 时才解除最小化。
            if boolAttr(targetWin, kAXMinimizedAttribute) == true {
                wasHiddenOrMinimized = true
                if !allowFlash {
                    return earlyFail("preflight_window_hidden_no_flash", decision: "blocked_hidden_or_minimized")
                }
                if !dryRun {
                    let unminOk = AXUIElementSetAttributeValue(targetWin, kAXMinimizedAttribute as CFString, kCFBooleanFalse) == .success
                    if !unminOk {
                        return earlyFail("preflight_window_hidden_no_flash", decision: "blocked_hidden_or_minimized")
                    }
                    usleep(240_000)
                }
            }

            let expectedText = normalizeComposerText(text)
            if !dryRun && expectedText.isEmpty {
                return earlyFail("empty_text", decision: "not_needed")
            }

            // Checkpoint 1（切往目标会话 B 前）：
            // - dry-run 或 strictAtomic 全程只读，绝不切会话；
            // - 前台目标宿主绝不自动切会话（直接返回 preflight_session_not_matched 进入安全等待）；
            // - 后台目标宿主必须同时满足：未隐藏/未最小化、无取消/超时、当前无草稿/附件、目标侧栏行唯一可信、
            //   且原会话 A 身份唯一可识别并可自动恢复；任一前提不满足立即安全等待，零切走。
            var switchedOriginalAnchor: OriginalSessionAnchor? = nil
            if let sess = sessionTitle, !sess.isEmpty {
                switch currentSessionMatchState(in: targetWin, sessionTitle: sess) {
                case .matched:
                    break
                case .notMatched:
                    let decision: String
                    if case .ambiguous = resolveUniqueSidebarSessionRow(in: targetWin, sessionTitle: sess) {
                        decision = "blocked_target_ambiguous"
                    } else {
                        decision = "blocked_target_not_found"
                    }
                    return earlyFail("preflight_session_not_matched", decision: decision)
                case .switchable(let targetRow):
                    if dryRun || strictAtomic {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_readonly_or_atomic")
                    }
                    if wasHiddenOrMinimized {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_hidden_or_minimized")
                    }
                    guard isTargetProvenInBackground(pid: pid) else {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_foreground")
                    }
                    if let cancel = shouldCancel, cancel() {
                        return earlyFail("preflight_cancelled", decision: "blocked_cancelled_or_timeout")
                    }
                    if let dl = deadline, Date() >= dl {
                        return earlyFail("preflight_timeout", decision: "blocked_cancelled_or_timeout")
                    }
                    if hasAnyDraftOrAttachment(in: targetWin) {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_draft_or_attachment")
                    }

                    let origAnchor: OriginalSessionAnchor
                    switch identifyRestorableOriginalSession(in: targetWin, excludingTarget: sess) {
                    case .restorable(let anchor):
                        origAnchor = anchor
                    case .unidentifiable(let reason):
                        return earlyFail("preflight_session_not_matched", decision: "blocked_original_unidentifiable:\(reason)")
                    case .ambiguous(let reason):
                        return earlyFail("preflight_session_not_matched", decision: "blocked_original_ambiguous:\(reason)")
                    }

                    // 切往 B 前最终复核：仍处后台、无草稿/附件、无取消/超时
                    guard isTargetProvenInBackground(pid: pid) else {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_user_takeover_before_switch", originalSession: origAnchor.label)
                    }
                    if hasAnyDraftOrAttachment(in: targetWin) {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_draft_or_attachment", originalSession: origAnchor.label)
                    }

                    let sw = performBackgroundSidebarRowSwitch(
                        pid: pid,
                        targetWin: targetWin,
                        row: targetRow,
                        wantedSession: sess,
                        expectedPreviousSession: origAnchor.label,
                        deadline: deadline,
                        shouldCancel: shouldCancel
                    )
                    if sw.abortedByForeground {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_user_takeover_before_switch", originalSession: origAnchor.label)
                    }
                    if sw.abortedByControl {
                        let ctrlDet = (shouldCancel?() == true) ? "preflight_cancelled" : "preflight_timeout"
                        return earlyFail(ctrlDet, decision: "blocked_cancelled_or_timeout", originalSession: origAnchor.label)
                    }
                    if sw.abortedByThirdSession {
                        return earlyFail("preflight_session_not_matched", decision: "blocked_third_session_during_switch", originalSession: origAnchor.label)
                    }
                    guard sw.switched else {
                        return earlyFail("preflight_session_not_matched", decision: "switch_to_target_failed", originalSession: origAnchor.label)
                    }
                    switchedOriginalAnchor = origAnchor
                }
            }

            var witnessedUserTurn = false
            // 后台临时切换期间严格禁用 Tier-2 前台微闪与剪贴板，全程保持不激活、不打扰、不碰剪贴板
            let effectiveAllowFlash = (switchedOriginalAnchor == nil) && allowFlash
            let effectiveWindowFilterForVerify: String? = matchedViaSidebarFallback ? nil : windowTitle

            func executeDeliveryPhase() -> ActionResultDTO {
                var readbackFailure: ReadbackFailure?
                func result(_ detail: String, ok: Bool = false) -> ActionResultDTO {
                    ActionResultDTO(ok: ok, action: "bg-send", detail: detail, app: appName, pid: pid, path: nil,
                                    readbackFailure: readbackFailure)
                }

                // Checkpoint 2（切到 B 后、写前复核）：
                // 若临时切到 B 后用户切入前台、切至第三会话 C、或任务已取消/超时，立即中止（0 写入）
                if switchedOriginalAnchor != nil {
                    if !isTargetProvenInBackground(pid: pid) {
                        return result("deferred_busy")
                    }
                    if let sess = sessionTitle, !sess.isEmpty,
                       !currentSessionMatchState(in: targetWin, sessionTitle: sess).isMatched {
                        return result("preflight_session_not_matched")
                    }
                    if let cancel = shouldCancel, cancel() {
                        return result("preflight_cancelled")
                    }
                    if let dl = deadline, Date() >= dl {
                        return result("preflight_timeout")
                    }
                }

                let winFrame = frameAttr(targetWin)
                let winBottomY = (winFrame?.y ?? 0) + (winFrame?.height ?? 800)

                struct InputCandidate {
                    let elem: AXUIElement
                    let role: String
                    let frame: RectDTO
                    let score: Double
                }
                struct ButtonCandidate {
                    let elem: AXUIElement
                    let title: String
                    let desc: String
                    let frame: RectDTO
                    let enabled: Bool
                }

                var inputs: [InputCandidate] = []
                var buttons: [ButtonCandidate] = []
                var visited = 0
                var scanControlAbort: String? = nil
                var visibleDocuments = 0
                var userHeadings: [AXUIElement] = []
                let watchChat = appName == "ChatGPT" && !dryRun && !noSubmit && sessionTitle != nil

                func collect(_ elem: AXUIElement, depth: Int, readOnlyRecheck: Bool = false) {
                    guard scanControlAbort == nil else { return }
                    guard depth <= 50, visited < 25000 else {
                        if readOnlyRecheck { scanControlAbort = "write_unverified_focus_changed" }
                        return
                    }
                    visited += 1
                    if !dryRun && (visited & 0x7F) == 0 {
                        if let cancel = shouldCancel, cancel() { scanControlAbort = "preflight_cancelled"; return }
                        if let dl = deadline, Date() >= dl { scanControlAbort = "preflight_timeout"; return }
                    }
                    let role = stringAttr(elem, kAXRoleAttribute) ?? ""
                    if isInactiveHiddenWebArea(elem, role: role, windowFrame: winFrame) { return }
                    if role == "AXWebArea" { visibleDocuments += 1 }
                    if watchChat && role == "AXHeading" && isChatUserHeading(elem) { userHeadings.append(elem) }
                    if readOnlyRecheck && (role.isEmpty || (interactiveRoles.contains(role) &&
                        role != "AXWebArea" && role != "AXTextArea" && boolAttr(elem, kAXFocusedAttribute) == true)) {
                        scanControlAbort = "write_unverified_focus_changed"
                        return
                    }
                    let enabled = boolAttr(elem, kAXEnabledAttribute) ?? true

                    if isEditableTextInput(elem, role: role), enabled, let f = frameAttr(elem), f.width >= 100, f.height >= 16 {
                        let roleBonus = (role == "AXTextArea") ? 2000.0 : 500.0
                        let posBonus = f.y * 2.0
                        let widthBonus = f.width
                        let ph = ((stringAttr(elem, "AXPlaceholderValue") ?? "") + " " + (stringAttr(elem, kAXDescriptionAttribute) ?? "")).lowercased()
                        let searchPenalty = (ph.contains("search") || ph.contains("搜索") || ph.contains("filter")) ? -3500.0 : 0.0
                        let score = roleBonus + posBonus + widthBonus + searchPenalty
                        inputs.append(InputCandidate(elem: elem, role: role, frame: f, score: score))
                    } else if !readOnlyRecheck, role == "AXButton", let f = frameAttr(elem), f.width >= 14, f.height >= 14 {
                        buttons.append(ButtonCandidate(
                            elem: elem,
                            title: stringAttr(elem, kAXTitleAttribute) ?? "",
                            desc: stringAttr(elem, kAXDescriptionAttribute) ?? "",
                            frame: f,
                            enabled: enabled
                        ))
                    }

                    for child in childrenOf(elem).reversed() {
                        if scanControlAbort != nil { return }
                        collect(child, depth: depth + 1, readOnlyRecheck: readOnlyRecheck)
                    }
                }

                collect(targetWin, depth: 0)
                if let abortDet = scanControlAbort {
                    return result(abortDet)
                }
                if inputs.isEmpty {
                    // 常驻 RPC 首次访问后台/刚恢复的 Electron 窗口时，AXWebArea 内部 DOM 可能尚未挂载完；
                    // 重新声明一次 AXManualAccessibility 并短暂等待后仅重扫一次，避免误报 no_composer_found。
                    ensureElectronAccessibility(appElem: appElem)
                    usleep(220_000)
                    if !dryRun {
                        if let cancel = shouldCancel, cancel() { return result("preflight_cancelled") }
                        if let dl = deadline, Date() >= dl { return result("preflight_timeout") }
                    }
                    visited = 0
                    buttons.removeAll()
                    visibleDocuments = 0
                    userHeadings.removeAll()
                    collect(targetWin, depth: 0)
                    if let abortDet = scanControlAbort {
                        return result(abortDet)
                    }
                }

                guard let composer = inputs.max(by: { $0.score < $1.score }) else {
                    return result("no_composer_found")
                }

                // 草稿读取失败（AX 返回 nil）、含正文/纯空格草稿或含附件绝不当作空输入框
                guard let initialHasDraft = hasInitialTextDraft(composer.elem) else {
                    return result("preflight_draft_check_unreadable")
                }
                if initialHasDraft {
                    return result("preflight_draft_not_empty")
                }
                if hasComposerAttachments(composer.elem) {
                    return result("preflight_draft_has_attachments")
                }

                if dryRun {
                    return result(
                        "dry_run_ready:composer=\(composer.role)@\(Int(composer.frame.x)),\(Int(composer.frame.y))(\(Int(composer.frame.width))x\(Int(composer.frame.height))) buttons=\(buttons.count)",
                        ok: true
                    )
                }

                let pinnedTitle = stringAttr(targetWin, kAXTitleAttribute)
                let pinnedWebTitle = primaryWebAreaTitle(in: targetWin)
                let pinnedTargetRow: VerifiedSidebarSessionRow? = {
                    guard let sess = sessionTitle, !sess.isEmpty else { return nil }
                    if case .unique(let row) = resolveUniqueSidebarSessionRow(in: targetWin, sessionTitle: sess, deadline: deadline, shouldCancel: shouldCancel) {
                        return row
                    }
                    return nil
                }()
                let shortLine = !expectedText.contains("\n") && expectedText.utf16.count <= 80

                // 键盘事件只能定向到进程；不能因为旧输入框还能读，就向另一个已获得焦点的控件发键。
                func composerFocused() -> Bool {
                    guard boolAttr(composer.elem, kAXFocusedAttribute) == true else { return false }
                    var ref: CFTypeRef?
                    if AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &ref) == .success,
                       let focused = ref {
                        return CFEqual(focused as! AXUIElement, composer.elem)
                    }
                    return true
                }

                // 写前允许上层稍后再试。发过任何正文事件后，即使 AX 仍显示空，也不能证明没有输入。
                let startHidCounters = hidInputCounterProvider()
                let startTargetFrontmost = (NSWorkspace.shared.frontmostApplication?.processIdentifier == pid)
                func sessionStillPinned(fullVerify: Bool) -> Bool {
                    if stringAttr(targetWin, kAXTitleAttribute) != pinnedTitle {
                        return false
                    }
                    if let pw = pinnedWebTitle, primaryWebAreaTitle(in: targetWin) != pw {
                        return false
                    }
                    if !fullVerify, let row = pinnedTargetRow, isSidebarRowSelected(row) {
                        return true
                    }
                    return verifyTargetStillMatches(win: targetWin, windowTitle: effectiveWindowFilterForVerify, sessionTitle: sessionTitle)
                }
                func contextIssue(afterWrite: Bool, foreground: Bool = false, fullSessionVerify: Bool = false) -> String? {
                    if afterWrite {
                        if let cancel = shouldCancel, cancel() { return "write_unverified_cancelled" }
                        if let dl = deadline, Date() >= dl { return "write_unverified_timeout" }
                        let nowTargetFrontmost = (NSWorkspace.shared.frontmostApplication?.processIdentifier == pid)
                        // 仅当目标 App 本身处于前台（或写入期间用户切入目标 App）时才将全局 HID 计数变化视为目标并发输入；
                        // 用户在其他前台应用的键入或点击绝不误杀后台目标投递（目标自身改稿仍由逐块前缀与终态精确比对拦截）。
                        if nowTargetFrontmost && (!startTargetFrontmost || hidInputCounterProvider() != startHidCounters) {
                            return "write_unverified_user_input_detected"
                        }
                    }
                    if !sessionStillPinned(fullVerify: fullSessionVerify || !afterWrite) {
                        return afterWrite ? "write_unverified_session_changed" : "preflight_session_not_matched"
                    }
                    if hasComposerAttachments(composer.elem) {
                        return afterWrite ? "write_unverified_attachments_changed" : "preflight_draft_has_attachments"
                    }
                    if (afterWrite || foreground) && (!composerFocused() ||
                        (foreground && NSWorkspace.shared.frontmostApplication?.processIdentifier != pid)) {
                        return afterWrite ? "write_unverified_focus_changed" : "preflight_session_not_matched"
                    }
                    return nil
                }

                func preflight(foreground: Bool = false) -> String? {
                    if let cancel = shouldCancel, cancel() { return "preflight_cancelled" }
                    if let dl = deadline, Date() >= dl { return "preflight_timeout" }
                    if !foreground {
                        let nowTargetFrontmost = (NSWorkspace.shared.frontmostApplication?.processIdentifier == pid)
                        // 若在写前准备阶段（扫描 AX 树 / SkyLight 无抬窗聚焦）期间用户切入目标 App，或目标处于前台且出现新键鼠活动，
                        // 在写出第 1 个字符前立即写前退避（deferred_busy，0 残文，可安全重试），杜绝先写半截再中断。
                        if nowTargetFrontmost && (!startTargetFrontmost || hidInputCounterProvider() != startHidCounters) {
                            return "deferred_busy"
                        }
                        if nowTargetFrontmost && minIdleSeconds > 0 && idleSecondsProvider() < minIdleSeconds {
                            return "deferred_busy"
                        }
                        if switchedOriginalAnchor != nil && !isTargetProvenInBackground(pid: pid) {
                            return "deferred_busy"
                        }
                    }
                    guard let draft = hasInitialTextDraft(composer.elem) else { return "preflight_draft_check_unreadable" }
                    if draft { return "preflight_draft_not_empty" }
                    return contextIssue(afterWrite: false, foreground: foreground)
                }

                func webAreaAncestor(_ elem: AXUIElement) -> AXUIElement? {
                    var cur = parentOf(elem)
                    var hops = 0
                    while let p = cur, hops < 24 {
                        hops += 1
                        if (stringAttr(p, kAXRoleAttribute) ?? "") == "AXWebArea" {
                            return p
                        }
                        cur = parentOf(p)
                    }
                    return nil
                }

                // 富文本（含空白 Electron/Chromium contenteditable 输入框）的 AXValue 常忽略外部赋值或仅作占位符；
                // 在第一笔写入前就通过角色、子节点或 Chromium DOM 属性识别并选择 SkyLight 定向键入，避免误走 AXSetValue 导致 write_unverified_empty。
                func isWebRichTextComposer(_ elem: AXUIElement, role: String) -> Bool {
                    if role == "AXGroup" || role == "AXWebArea" || !childrenOf(elem).isEmpty {
                        return true
                    }
                    if let sub = stringAttr(elem, kAXSubroleAttribute), sub == "AXContentEditable" {
                        return true
                    }
                    var domClasses: CFTypeRef?
                    if AXUIElementCopyAttributeValue(elem, "AXDOMClassList" as CFString, &domClasses) == .success, domClasses != nil {
                        return true
                    }
                    if let domId = stringAttr(elem, "AXDOMIdentifier"), !domId.isEmpty {
                        return true
                    }
                    return false
                }
                let richText = isWebRichTextComposer(composer.elem, role: composer.role)
                let originalDocument = webAreaAncestor(composer.elem)
                let useRichTextEquivalence = richText || originalDocument != nil
                let originalParent = parentOf(composer.elem)
                let originalDOMID = stringAttr(composer.elem, "AXDOMIdentifier")
                let singleInputAtStart = inputs.count == 1 && windows.count == 1 && visibleDocuments == 1
                let priorUserHeadings = userHeadings

                // Electron 释放编辑焦点时，后台应用可能只返回 AXError.noValue。
                // 只有原文档或原编辑器本身明确持有焦点才接受，其他控件和查询失败均拒绝。
                func ownsReadOnlyFocus(document: AXUIElement) -> Bool {
                    guard let editorFocused = boolAttr(composer.elem, kAXFocusedAttribute) else { return false }
                    let focused = editorFocused ? composer.elem : document
                    guard editorFocused || boolAttr(document, kAXFocusedAttribute) == true else { return false }
                    var ref: CFTypeRef?
                    switch AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &ref) {
                    case .success:
                        guard let element = ref else { return false }
                        return CFEqual(element as! AXUIElement, focused)
                    case .noValue: return true
                    default: return false
                    }
                }

                // 只能在提交动作已成功发出后调用。失焦后不向任何控件写入，也不重设焦点。
                // 重新枚举原窗口，避免读取仍能返回空值的旧 AX 句柄、同名窗口或另一输入框。
                func originalEditorAfterBlur(confirmingEmpty: Bool) -> Bool {
                    var ref: CFTypeRef?
                    guard singleInputAtStart, !startTargetFrontmost, isTargetProvenInBackground(pid: pid),
                          richText, composer.role == "AXTextArea", let parent = originalParent,
                          let document = originalDocument, let title = pinnedWebTitle, let session = sessionTitle,
                          windowTitleMatchesSession(title, sessionTitle: session),
                          stringAttr(document, kAXTitleAttribute) == title, ownsReadOnlyFocus(document: document),
                          AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &ref) == .success,
                          let liveWindows = ref as? [AXUIElement], liveWindows.count == 1,
                          CFEqual(liveWindows[0], targetWin) else { return false }
                    // 仍看见已提交原文时，仅确认原控件仍挂在原父节点上。此时段落可能正在销毁；
                    // 在两次读空时才分别遍历完整窗口，确认可见文档和输入框均唯一。
                    if confirmingEmpty {
                        visited = 0
                        visibleDocuments = 0
                        userHeadings.removeAll(keepingCapacity: true)
                        inputs.removeAll(keepingCapacity: true)
                        collect(targetWin, depth: 0, readOnlyRecheck: true)
                        guard scanControlAbort == nil, visibleDocuments == 1, inputs.count == 1,
                              let current = inputs.first, CFEqual(current.elem, composer.elem),
                              current.role == composer.role else { return false }
                    }
                    guard boolAttr(composer.elem, kAXEnabledAttribute) == true,
                          childrenOf(parent).contains(where: { CFEqual($0, composer.elem) }),
                          let owner = parentOf(composer.elem), CFEqual(owner, parent),
                          let web = webAreaAncestor(composer.elem), CFEqual(web, document),
                          stringAttr(composer.elem, "AXDOMIdentifier") == originalDOMID,
                          stringAttr(targetWin, kAXTitleAttribute) == pinnedTitle,
                          stringAttr(document, kAXTitleAttribute) == title,
                          ownsReadOnlyFocus(document: document), !hasComposerAttachments(composer.elem),
                          isTargetProvenInBackground(pid: pid) else { return false }
                    return true
                }

                // 仅在本方已经发出回车、原节点失效时检查替换节点。不得向新节点发键或抢回焦点。
                func replacedEditorWitness() -> (editor: AXUIElement, heading: AXUIElement)? {
                    var ref: CFTypeRef?
                    guard watchChat, singleInputAtStart, !priorUserHeadings.isEmpty, !startTargetFrontmost,
                          richText, composer.role == "AXTextArea", let id = originalDOMID, !id.isEmpty,
                          let document = originalDocument, let title = pinnedWebTitle, let session = sessionTitle,
                          windowTitleMatchesSession(title, sessionTitle: session),
                          isTargetProvenInBackground(pid: pid), sessionStillPinned(fullVerify: true),
                          AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &ref) == .success,
                          let wins = ref as? [AXUIElement], wins.count == 1, CFEqual(wins[0], targetWin) else { return nil }
                    visited = 0
                    visibleDocuments = 0
                    inputs.removeAll(keepingCapacity: true)
                    userHeadings.removeAll(keepingCapacity: true)
                    collect(targetWin, depth: 0, readOnlyRecheck: true)
                    guard scanControlAbort == nil, visibleDocuments == 1, inputs.count == 1,
                          let next = inputs.first, next.role == composer.role, !CFEqual(next.elem, composer.elem),
                          stringAttr(next.elem, "AXDOMIdentifier") == id,
                          let doc = webAreaAncestor(next.elem), CFEqual(document, doc),
                          let heading = appendedUserTurn(previous: priorUserHeadings, current: userHeadings, text: expectedText),
                          let headingDoc = webAreaAncestor(heading), CFEqual(headingDoc, document),
                          stringAttr(document, kAXTitleAttribute) == title else { return nil }
                    var focus: CFTypeRef?
                    switch AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &focus) {
                    case .noValue: break
                    case .success:
                        guard let focus else { return nil }
                        let node = focus as! AXUIElement
                        guard CFEqual(node, next.elem) || CFEqual(node, document) else { return nil }
                    default: return nil
                    }
                    let snap = readComposerSnapshot(next.elem)
                    guard let top = snap.topRaw, snap.merge.resolvedText == "",
                          !hasComposerAttachments(next.elem), boolAttr(next.elem, kAXEnabledAttribute) == true,
                          stringAttr(next.elem, kAXValueAttribute) == top,
                          stringAttr(targetWin, kAXTitleAttribute) == pinnedTitle,
                          isTargetProvenInBackground(pid: pid) else { return nil }
                    return (next.elem, heading)
                }

                // 只对本次定向分块自动提交启用缩进投影。草稿、试写清理、精确撤回均不授权。
                var settledTop: String?
                func readWritten(_ posted: String, phase: ReadbackFailure.Phase, chunked: Bool) -> String? {
                    let bound = chunked && !noSubmit && (richText ||
                        (useRichTextEquivalence && expectedText.hasPrefix("[synapse:")))
                    let snap = stableComposerSnapshot(composer.elem, expectedWrite: bound ? posted : nil)
                    let cause: String
                    switch snap.merge {
                    case .resolved(let text):
                        if bound && phase == .settle { settledTop = snap.topRaw }
                        if bound && phase == .authorize, let top = settledTop,
                           snap.topRaw?.utf8.elementsEqual(top.utf8) != true {
                            cause = "top_projection_changed"
                        } else {
                            return text
                        }
                    case .unreadable: cause = "ax_unreadable"
                    case .contradiction(let issue): cause = issue
                    }
                    if readbackFailure == nil {
                        readbackFailure = ReadbackFailure(phase: phase, cause: cause, postedUTF16: posted.utf16.count,
                            topUTF16: snap.topRaw?.utf16.count, paragraphCount: snap.rawParagraphs.count)
                    }
                    return nil
                }

                func contentIssue(
                    settledRawSnapshot: String? = nil,
                    writeEvidence: ReadbackAuthorization.WriteEvidence = .none
                ) -> String? {
                    guard let value = readWritten(expectedText, phase: .authorize, chunked: writeEvidence.chunkedRichTextWrite) else {
                        if let issue = contextIssue(afterWrite: true) { return issue }
                        return readbackFailure?.cause == "top_projection_changed" ? "text_truncated_or_mismatch" : "write_unverified_unreadable"
                    }
                    // 写后收敛到发键前逐字节零漂移锁：任何 1 字节变化（含删/加空行、插入零宽字符、改空格）均立即拦截
                    if let snapshot = settledRawSnapshot,
                       !ReadbackAuthorization.matchesExactRawSnapshot(liveRaw: value, settledRawSnapshot: snapshot) {
                        return noSubmit ? "cleanup_aborted_content_changed" : "text_truncated_or_mismatch"
                    }
                    let tier: ReadbackAuthorization.Tier = noSubmit ? .strictCleanup : .submitAuthorization
                    let allowRich = noSubmit ? richText : useRichTextEquivalence
                    guard ReadbackAuthorization.evaluateFull(
                        expected: expectedText,
                        observed: value,
                        richText: allowRich,
                        tier: tier,
                        evidence: writeEvidence
                    ).matched else {
                        return noSubmit ? "cleanup_aborted_content_changed" : "text_truncated_or_mismatch"
                    }
                    return nil
                }

                func sendButton() -> AXUIElement? {
                    let compRect = composer.frame
                    let sendKeywords = ["send", "submit", "发送", "提交", "提问"]
                    let forbiddenBtnKeywords = [
                        "remove", "delete", "clear", "cancel", "close", "attach",
                        "feedback", "report", "bug",
                        "移除", "删除", "取消", "关闭", "附件", "反馈", "举报", "意见",
                    ]
                    func matchBest(_ list: [ButtonCandidate], refreshEnabled: Bool) -> AXUIElement? {
                        let nearbyButtons = list.filter { b in
                            let isEn = refreshEnabled ? (boolAttr(b.elem, kAXEnabledAttribute) ?? false) : b.enabled
                            guard isEn
                                && b.frame.y >= compRect.y - 24
                                && b.frame.y <= min(winBottomY, compRect.y + compRect.height + 90)
                                && b.frame.x >= compRect.x - 20
                                && b.frame.x <= compRect.x + compRect.width + 120 else { return false }
                            let label = (b.title + " " + b.desc).lowercased()
                            if forbiddenBtnKeywords.contains(where: { label.contains($0) }) { return false }
                            return sendKeywords.contains(where: { label.contains($0) })
                        }
                        return nearbyButtons.max { a, b in
                            (a.frame.x * 2.0 + a.frame.y) < (b.frame.x * 2.0 + b.frame.y)
                        }?.elem
                    }
                    // 优先直接复核初扫已收集的邻近按钮（避免写完后重扫 25,000 个历史消息节点）
                    if let fastHit = matchBest(buttons, refreshEnabled: true) {
                        return fastHit
                    }
                    buttons.removeAll()
                    visited = 0
                    func collectButtons(_ elem: AXUIElement, depth: Int) {
                        guard depth <= 50, visited < 8000 else { return }
                        visited += 1
                        let role = stringAttr(elem, kAXRoleAttribute) ?? ""
                        if role == "AXButton", let f = frameAttr(elem), f.width >= 14, f.height >= 14 {
                            let enabled = boolAttr(elem, kAXEnabledAttribute) ?? true
                            buttons.append(ButtonCandidate(
                                elem: elem,
                                title: stringAttr(elem, kAXTitleAttribute) ?? "",
                                desc: stringAttr(elem, kAXDescriptionAttribute) ?? "",
                                frame: f,
                                enabled: enabled
                            ))
                        }
                        for child in childrenOf(elem).reversed() {
                            collectButtons(child, depth: depth + 1)
                        }
                    }
                    collectButtons(targetWin, depth: 0)
                    return matchBest(buttons, refreshEnabled: false)
                }

                enum Channel { case ax, pid, sky, flash }

                // 写入、整段收敛、动作前三处各有独立的检查目的。不可读的历史不会被后续回读抹去。
                // AX 无法原子地比较并提交。发出 Return/AXPress 后，只有外层原会话回执能确认实收。
                func finish(
                    _ channel: Channel,
                    sawText: Bool = false,
                    writeEvidence: ReadbackAuthorization.WriteEvidence = .none
                ) -> ActionResultDTO {
                    let finalTier: ReadbackAuthorization.Tier = noSubmit ? .strictCleanup : .submitAuthorization
                    let allowRich = noSubmit ? richText : useRichTextEquivalence
                    let effectiveEvidence: ReadbackAuthorization.WriteEvidence = (channel == .sky || channel == .pid) ? writeEvidence : .none
                    let settled = ReadbackAuthorization.settleReadback(
                        expected: expectedText,
                        richText: allowRich,
                        maxAttempts: channel == .sky ? 5 : 3,
                        intervalUs: channel == .ax || channel == .flash ? 50_000 : 60_000,
                        tier: finalTier,
                        writeEvidence: effectiveEvidence,
                        readText: { readWritten(expectedText, phase: .settle, chunked: effectiveEvidence.chunkedRichTextWrite) },
                        contextIssue: { contextIssue(afterWrite: true, foreground: channel == .flash) },
                        sleepUs: { usleep($0) }
                    )
                    if let issue = contextIssue(afterWrite: true, foreground: channel == .flash) { return result(issue) }
                    guard !settled.sawUnreadable, let value = settled.value else { return result("write_unverified_unreadable") }
                    if value.isEmpty {
                        return result(sawText || settled.sawNonEmpty ? "write_unverified_state_lost" : "write_unverified_empty")
                    }
                    guard settled.matched, let settledRawSnapshot = settled.settledRawSnapshot else {
                        // noSubmit 下除严格前段字符截断（如 571->495 写校验）外，一切正文异动/增删空行/行内零宽字符一律返回 cleanup_aborted_content_changed，0 Cmd+A / 0 Delete
                        let isPurePrefixTruncation = expectedText.utf8.starts(with: value.utf8) && value.utf8.count < expectedText.utf8.count
                        if noSubmit && !isPurePrefixTruncation {
                            return result("cleanup_aborted_content_changed")
                        }
                        return result("text_truncated_or_mismatch")
                    }
                    // 先确认宿主已稳定接受正文，再扫描按钮。扫描耗时不计入最后一次核对到发键的间隙。
                    if let issue = contentIssue(settledRawSnapshot: settledRawSnapshot, writeEvidence: effectiveEvidence) { return result(issue) }
                    let settledRange = selectedRangeAttr(composer.elem)
                    let finalTop = stringAttr(composer.elem, kAXValueAttribute)
                    var blocked: String?
                    var deletingProbe = false
                    func authorize() -> Bool {
                        blocked = contextIssue(afterWrite: true, foreground: channel == .flash, fullSessionVerify: true)
                            ?? contentIssue(settledRawSnapshot: settledRawSnapshot, writeEvidence: effectiveEvidence)
                        guard blocked == nil else { return false }
                        // AX 子树读取可能跨越一次用户编辑。发键时重验选区与顶层原值，
                        // 试写清理只允许删除本次完整选区，绝不删除新选中的局部内容。
                        if let initial = settledRange {
                            let current = selectedRangeAttr(composer.elem)
                            let valid = deletingProbe
                                ? (current?.location == 0 && current?.length == (finalTop ?? value).utf16.count)
                                : (initial.length == 0 && current?.location == initial.location && current?.length == 0)
                            if !valid {
                                blocked = noSubmit ? "cleanup_aborted_content_changed" : "write_unverified_selection_changed"
                                return false
                            }
                        }
                        if let top = finalTop,
                           stringAttr(composer.elem, kAXValueAttribute)?.utf8.elementsEqual(top.utf8) != true {
                            blocked = noSubmit ? "cleanup_aborted_content_changed" : "text_truncated_or_mismatch"
                            return false
                        }
                        // 最后一次跨进程读取期间目标可能转入前台，不用其他应用的键鼠活动拦截后台投递。
                        if NSWorkspace.shared.frontmostApplication?.processIdentifier == pid &&
                            (!startTargetFrontmost || hidInputCounterProvider() != startHidCounters) {
                            blocked = "write_unverified_user_input_detected"
                            return false
                        }
                        return true
                    }
                    if noSubmit {
                        let selected = channel == .sky
                            ? SkyLightDriver.postKeyToPid(pid: pid, keyCode: 0, flags: .maskCommand, beforePost: authorize)
                            : DesktopActor.sendKeyToPid("cmd+a", pid: pid, beforePost: authorize).ok
                        guard selected else { return result(blocked ?? "write_unverified_cleanup") }
                        usleep(30_000)
                        deletingProbe = true
                        let deleted = channel == .sky
                            ? SkyLightDriver.postKeyToPid(pid: pid, keyCode: 51, beforePost: authorize)
                            : DesktopActor.sendKeyToPid("delete", pid: pid, beforePost: authorize).ok
                        guard deleted else { return result(blocked ?? "write_unverified_cleanup") }
                        for _ in 0..<5 {
                            usleep(60_000)
                            if let issue = contextIssue(afterWrite: true) { return result(issue) }
                            if readComposerText(composer.elem)?.isEmpty == true {
                                let tier = channel == .sky ? "skylight" : "tier1"
                                return result("\(tier)_no_submit_verified:len=\(value.count),cleaned=true", ok: true)
                            }
                        }
                        return result("write_unverified_cleanup")
                    }

                    let transport: String
                    let posted: Bool
                    switch channel {
                    case .ax, .pid:
                        if let button = sendButton() {
                            guard authorize() else { return result(blocked ?? "write_unverified_content") }
                            transport = "ax_press"
                            posted = AXUIElementPerformAction(button, kAXPressAction as CFString) == .success
                        } else {
                            transport = "pid"
                            posted = DesktopActor.sendKeyToPid("return", pid: pid, beforePost: authorize).ok
                        }
                    case .sky:
                        transport = "skylight"
                        posted = SkyLightDriver.postKeyToPid(pid: pid, keyCode: 36, beforePost: authorize)
                    case .flash:
                        transport = "flash"
                        posted = DesktopActor.sendKey("return", beforePost: authorize).ok
                    }
                    if let issue = blocked { return result(issue) }
                    if !posted && transport != "ax_press" { return result("write_unverified_submit_key") }
                    if posted {
                        // 回复套接字或切回原会话之前落盘，即使客户端断开也可只读复核。
                        func recordClear() -> ActionResultDTO {
                            let detail = "submit_unconfirmed_\(transport)_cleared"
                            _ = writeNativeSubmitProofAtomically(
                                path: submitProofFile, attemptId: attemptId, expectedText: text,
                                appName: appName, pid: pid, sessionTitle: sessionTitle, transport: transport,
                                submitObserved: true, submitDetail: detail, switchReport: nil,
                                witnessedUserTurn: witnessedUserTurn)
                            return result(detail)
                        }
                        // 提交只执行一次。只有本次稳定原文仍可见时才延长只读等待。
                        // 短暂空值、并发改稿、上下文变化都不能为后来一次清空出具证明。
                        let started = ProcessInfo.processInfo.systemUptime
                        var sawEmpty = false
                        var sawBlur = false
                        var lastSnapshot: ComposerSnapshot?
                        var reason = "clear_timeout"
                        for delay in [100_000, 120_000, 160_000, 220_000, 300_000, 400_000,
                                      450_000, 450_000, 450_000, 450_000] as [useconds_t] {
                            usleep(sawEmpty ? 40_000 : delay)
                            let issue = contextIssue(afterWrite: true, foreground: channel == .flash, fullSessionVerify: sawEmpty)
                            if let issue {
                                guard channel == .sky, issue == "write_unverified_focus_changed" else {
                                    reason = issue
                                    break
                                }
                                sawBlur = true
                            }
                            if ProcessInfo.processInfo.systemUptime - started > 3.6 { break }
                            let written = effectiveEvidence.chunkedRichTextWrite ? expectedText : nil
                            // 以一次顶层读取绑定段落快照，避免额外读取漏掉短暂改稿。
                            let before = sawBlur && !sawEmpty ? childrenOf(composer.elem) : []
                            let snap = sawBlur ? readComposerSnapshot(composer.elem, expectedWrite: written)
                                : stableComposerSnapshot(composer.elem, expectedWrite: written)
                            lastSnapshot = snap
                            if sawBlur && snap.topRaw == nil {
                                reason = "clear_unreadable"
                                guard channel == .sky, !sawEmpty, let first = replacedEditorWitness() else { break }
                                usleep(40_000)
                                guard let again = replacedEditorWitness(),
                                      CFEqual(first.editor, again.editor), CFEqual(first.heading, again.heading),
                                      shouldCancel?() != true, deadline.map({ Date() < $0 }) ?? true,
                                      ProcessInfo.processInfo.systemUptime - started <= 3.6 else { break }
                                witnessedUserTurn = true
                                return recordClear()
                            }
                            // Chromium 重绘时，一次读取可能横跨两代段落。只有原文顶层逐字未变、
                            // 段落节点确已替换且可见各段仍按原顺序完整匹配时才丢弃这一帧。
                            // 这一帧不累计空值，不延长时限。稳定矛盾、外来字符或第二读变化立即拒签。
                            if !before.isEmpty, let top = finalTop, !top.isEmpty, top != "\n",
                               snap.topRaw?.utf8.elementsEqual(top.utf8) == true,
                               snap.merge.resolvedText?.utf8.elementsEqual(settledRawSnapshot.utf8) != true {
                                let after = childrenOf(composer.elem)
                                var lines = expectedText.components(separatedBy: "\n")[...]
                                let intact = snap.rawParagraphs.allSatisfy { paragraph in
                                    guard !paragraph.isEmpty else { return true }
                                    guard let index = lines.firstIndex(where: { $0.utf8.elementsEqual(paragraph.utf8) }) else { return false }
                                    lines = lines[(index + 1)...]
                                    return true
                                }
                                if intact, !after.isEmpty, !before.elementsEqual(after, by: { CFEqual($0, $1) }),
                                   originalEditorAfterBlur(confirmingEmpty: false) {
                                    // 仅忽略重绘时消失的旧段落。取段落期间顶层发生的改稿必须立即拦截。
                                    guard stringAttr(composer.elem, kAXValueAttribute)?.utf8.elementsEqual(top.utf8) == true else {
                                        reason = "content_changed_after_submit"
                                        break
                                    }
                                    continue
                                }
                            }
                            guard let current = snap.merge.resolvedText else {
                                reason = "clear_unreadable"
                                break
                            }
                            if sawBlur {
                                guard originalEditorAfterBlur(confirmingEmpty: current.isEmpty) else {
                                    reason = "write_unverified_focus_changed"
                                    break
                                }
                                if shouldCancel?() == true { reason = "write_unverified_cancelled"; break }
                                if let dl = deadline, Date() >= dl { reason = "write_unverified_timeout"; break }
                                if ProcessInfo.processInfo.systemUptime - started > 3.6 { break }
                            }
                            if current.isEmpty {
                                if !sawEmpty {
                                    sawEmpty = true
                                    reason = "clear_unstable"
                                    continue
                                }
                                if sawBlur {
                                    // 扫描过程中若再次改稿或接手，不用先前的空快照出具证明。
                                    guard let top = snap.topRaw, stringAttr(composer.elem, kAXValueAttribute) == top,
                                          isTargetProvenInBackground(pid: pid) else {
                                        reason = "clear_unstable"
                                        break
                                    }
                                }
                                return recordClear()
                            }
                            guard !sawEmpty, current.utf8.elementsEqual(settledRawSnapshot.utf8),
                                  finalTop.map({ top in snap.topRaw?.utf8.elementsEqual(top.utf8) == true }) ?? true else {
                                reason = "content_changed_after_submit"
                                break
                            }
                        }
                        readbackFailure = ReadbackFailure(phase: .afterSubmit, cause: reason,
                            postedUTF16: expectedText.utf16.count, topUTF16: lastSnapshot?.topRaw?.utf16.count,
                            paragraphCount: lastSnapshot?.rawParagraphs.count ?? 0)
                    }
                    return result("submit_unconfirmed")
                }

                // 仅第一块连事件都没能创建才允许换通道。Shift+Return 与正文块同样会改变编辑器状态。
                func typeAndSubmit(_ channel: Channel) -> ActionResultDTO? {
                    let sky = channel == .sky
                    let hooks = DesktopActor.ChunkedWriteHooks(
                        preflight: { preflight() },
                        contextIssueAfterWrite: { contextIssue(afterWrite: true) },
                        isComposerFocused: { composerFocused() },
                        readText: { prefix in readWritten(prefix, phase: .prefix, chunked: true) },
                        sendNewline: { authorize in
                            if sky {
                                return SkyLightDriver.sendShiftReturnToPid(pid: pid, beforePost: authorize)
                            }
                            let ok = DesktopActor.sendKeyToPid("shift+return", pid: pid, beforePost: authorize).ok
                            if ok { usleep(30_000) }
                            return ok
                        },
                        sendChunk: { chunk, authorize in
                            sky
                                ? SkyLightDriver.typeChunkToPid(pid: pid, chunk: chunk, beforePost: authorize)
                                : DesktopActor.typeChunkToPid(chunk, pid: pid, beforePost: authorize)
                        },
                        sleepUs: { usleep($0) }
                    )
                    let outcome = ReadbackAuthorization.executeChunkedWriteAndVerify(
                        expectedText: expectedText,
                        richText: useRichTextEquivalence,
                        isRichTextComposer: richText,
                        maxUTF16Units: 16,
                        hooks: hooks
                    )
                    guard outcome.ok else {
                        if readbackFailure != nil, let issue = contextIssue(afterWrite: true) { return result(issue) }
                        if let det = outcome.detail {
                            return result(det)
                        }
                        return outcome.beforeFirstWrite ? nil : result("write_unverified_partial")
                    }
                    return finish(channel, sawText: outcome.sawText, writeEvidence: outcome.evidence)
                }

                var settable: DarwinBoolean = false
                let canSetValue = AXUIElementIsAttributeSettable(composer.elem, kAXValueAttribute as CFString, &settable) == .success
                    && settable.boolValue
                let skyWindow = SkyLightDriver.isAvailable ? SkyLightDriver.windowID(of: targetWin) : nil
                let preferSky = richText && skyWindow != nil
                if let issue = preflight() { return result(issue) }
                // 显式要求 --strict-atomic 时（严格禁止共享非原子编辑器自动提交），在任何交互前安全退避；
                // 默认模式下保留完整 3 段核验（写前会话/草稿/附件/HID空闲 + 逐块覆写与硬件输入计数器监测 + 提前 UTF-8 精确比对），
                // 提交后返回 submit_unconfirmed_<transport>_cleared，由外层权威会话日志核验唯一实收。
                if !noSubmit && strictAtomic {
                    let hasBgWriteChannel = (canSetValue && !preferSky) || (skyWindow != nil)
                    if !effectiveAllowFlash && !hasBgWriteChannel {
                        return result("preflight_react_requires_active_window")
                    }
                    return result("preflight_shared_editor_non_atomic_submit")
                }
                if !noSubmit && !effectiveAllowFlash && !((canSetValue && !preferSky) || (skyWindow != nil)) {
                    return result("preflight_react_requires_active_window")
                }
                _ = AXUIElementSetAttributeValue(composer.elem, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                usleep(60_000)
                if let issue = preflight() { return result(issue) }
                if canSetValue && !preferSky && composerFocused() {
                    let error = AXUIElementSetAttributeValue(composer.elem, kAXValueAttribute as CFString, text as CFString)
                    guard error == .success else { return result("write_unverified_ax_error") }
                    usleep(120_000)
                    return finish(.ax)
                }

                if shortLine && !preferSky && composerFocused(), let sent = typeAndSubmit(.pid) { return sent }

                // SkyLight 仅使用进程定向事件，不接触全局剪贴板、按键或鼠标。
                if let targetWid = skyWindow {
                    let prevPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
                    let prevWid = prevPid.flatMap { SkyLightDriver.frontWindowID(of: $0) }
                    defer {
                        if let pp = prevPid, pp != pid, NSWorkspace.shared.frontmostApplication?.processIdentifier == pp {
                            _ = SkyLightDriver.setAppActiveWithoutRaise(pid: pid, windowID: targetWid, active: false)
                            if let pw = prevWid { _ = SkyLightDriver.focusWindowWithoutRaise(pid: pp, windowID: pw) }
                        }
                    }
                    if SkyLightDriver.focusWindowWithoutRaise(pid: pid, windowID: targetWid).ok {
                        usleep(90_000)
                        if let issue = preflight() { return result(issue) }
                        let cx = composer.frame.x + min(120, composer.frame.width * 0.5)
                        let cy = composer.frame.y + composer.frame.height * 0.5
                        let origin = winFrame.map { CGPoint(x: $0.x, y: $0.y) }
                        if SkyLightDriver.postClickToPid(pid: pid, windowID: targetWid, x: cx, y: cy, windowOrigin: origin) {
                            _ = AXUIElementSetAttributeValue(composer.elem, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                            usleep(80_000)
                            if let issue = preflight() { return result(issue) }
                            if composerFocused(), let sent = typeAndSubmit(.sky) { return sent }
                        }
                    }
                }

                // 到这里从未写过正文，只有这种情况才能通知上层按空闲策略另行允许微闪。
                if noSubmit { return result("skylight_no_submit_rejected:unavailable") }
                guard effectiveAllowFlash else { return result("preflight_react_requires_active_window") }
                let prevApp = NSWorkspace.shared.frontmostApplication
                defer {
                    if let prev = prevApp, prev.processIdentifier != pid,
                       NSWorkspace.shared.frontmostApplication?.processIdentifier == pid {
                        _ = prev.activate(options: [.activateIgnoringOtherApps])
                    }
                }
                guard DesktopActor.focus(appName: appName, pid: pid, titleContains: windowTitle).ok,
                      NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { return result("flash_focus_failed") }
                if let issue = preflight() { return result(issue) }
                let cx = composer.frame.x + min(120, composer.frame.width * 0.5)
                let cy = composer.frame.y + composer.frame.height * 0.5
                guard DesktopActor.click(x: cx, y: cy, right: false, doubleClick: false).ok else {
                    return result("flash_focus_failed")
                }
                usleep(80_000)
                if let issue = preflight(foreground: true) { return result(issue) }
                var blockedPaste: String?
                let paste = DesktopActor.pasteText(text, preserveClipboard: true) {
                    blockedPaste = preflight(foreground: true)
                    return blockedPaste == nil
                }
                if let issue = blockedPaste { return result(issue) }
                guard paste.ok else { return result(paste.detail ?? "flash_paste_failed") }
                usleep(120_000)
                return finish(.flash)
            }

            let deliveryResult = executeDeliveryPhase()

            // Checkpoint 3（切回原会话 A 前独立复核 + 自动切回并核实恢复）：
            if let origAnchor = switchedOriginalAnchor, let targetSess = sessionTitle {
                let restore = restoreOriginalSessionAfterBackgroundSwitch(
                    pid: pid,
                    targetWin: targetWin,
                    original: origAnchor,
                    targetSession: targetSess,
                    deliveryDetail: deliveryResult.detail ?? ""
                )
                let decision: String
                if restore.alreadyOnOriginal {
                    decision = "switched_already_on_original"
                } else if restore.restored && restore.verified {
                    decision = "switched_and_restored_verified"
                } else if restore.aborted {
                    decision = "switched_restore_aborted:\(restore.detail)"
                } else {
                    decision = "switched_restore_unverified"
                }
                let report = SessionSwitchReport(
                    sessionSwitched: true,
                    originalSessionLabel: origAnchor.label,
                    targetSessionLabel: targetSess,
                    originalSessionRestored: restore.restored,
                    restoreVerified: restore.verified,
                    switchDecision: decision,
                    restoreDetail: restore.detail
                )
                let detStr = deliveryResult.detail ?? ""
                if detStr.hasPrefix("submit_unconfirmed_") && detStr.hasSuffix("_cleared") {
                    let trName = detStr
                        .replacingOccurrences(of: "submit_unconfirmed_", with: "")
                        .replacingOccurrences(of: "_cleared", with: "")
                    _ = writeNativeSubmitProofAtomically(
                        path: submitProofFile,
                        attemptId: attemptId,
                        expectedText: text,
                        appName: appName,
                        pid: pid,
                        sessionTitle: sessionTitle,
                        transport: trName,
                        submitObserved: true,
                        submitDetail: detStr,
                        switchReport: report,
                        witnessedUserTurn: witnessedUserTurn
                    )
                }
                return BackgroundSendDetailedResult(actionResult: deliveryResult, switchReport: report)
            }

            return BackgroundSendDetailedResult(
                actionResult: deliveryResult,
                switchReport: SessionSwitchReport.none(targetSession: sessionTitle)
            )
        }
    }

    /// 在已运行的 App 中执行带精确归属核验的主动会话跳转：
    /// 仅当唯一窗口标题精确归属匹配，或跨窗口存在唯一、身份可验证的真实侧栏会话行时才激活并切换；
    /// 无精确归属或存在同名歧义时直接拒绝，绝不抢焦点、绝不按按钮、绝不降级为 focused_app_only。
    static func jumpToRunningAppSession(appName: String, pid: Int32, sessionTitle: String) -> ActionResultDTO {
        let wanted = normalizeSessionLabel(sessionTitle)
        guard !wanted.isEmpty else {
            return ActionResultDTO(ok: false, action: "jump-session", detail: "empty_session_title", app: appName, pid: pid, path: nil)
        }
        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)

        var windowsRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
              let windows = windowsRef as? [AXUIElement], !windows.isEmpty else {
            return ActionResultDTO(ok: false, action: "jump-session", detail: "no_ax_windows", app: appName, pid: pid, path: nil)
        }

        let matchedWindows = windows.filter {
            windowTitleMatchesSession(stringAttr($0, kAXTitleAttribute) ?? "", sessionTitle: wanted)
        }
        if matchedWindows.count > 1 {
            return ActionResultDTO(ok: false, action: "jump-session", detail: "ambiguous_window_title", app: appName, pid: pid, path: nil)
        }
        if let targetWin = matchedWindows.first {
            if case .ambiguous = resolveUniqueSidebarSessionRow(in: targetWin, sessionTitle: wanted) {
                return ActionResultDTO(ok: false, action: "jump-session", detail: "ambiguous_session_title", app: appName, pid: pid, path: nil)
            }
            let focusRes = DesktopActor.focus(appName: appName, pid: pid, titleContains: stringAttr(targetWin, kAXTitleAttribute))
            guard focusRes.ok else { return focusRes }
            _ = AXUIElementPerformAction(targetWin, kAXRaiseAction as CFString)
            return ActionResultDTO(ok: true, action: "jump-session", detail: "raised_matching_window", app: appName, pid: pid, path: nil)
        }

        var uniqueCandidates: [(win: AXUIElement, row: VerifiedSidebarSessionRow)] = []
        for w in windows {
            switch resolveUniqueSidebarSessionRow(in: w, sessionTitle: wanted) {
            case .ambiguous:
                return ActionResultDTO(ok: false, action: "jump-session", detail: "ambiguous_session_title", app: appName, pid: pid, path: nil)
            case .unique(let row):
                uniqueCandidates.append((w, row))
            case .none:
                break
            }
        }
        if uniqueCandidates.isEmpty {
            return ActionResultDTO(ok: false, action: "jump-session", detail: "session_not_matched", app: appName, pid: pid, path: nil)
        }
        if uniqueCandidates.count > 1 {
            return ActionResultDTO(ok: false, action: "jump-session", detail: "ambiguous_session_title", app: appName, pid: pid, path: nil)
        }

        let candidate = uniqueCandidates[0]
        let focusRes = DesktopActor.focus(appName: appName, pid: pid, titleContains: stringAttr(candidate.win, kAXTitleAttribute))
        guard focusRes.ok else { return focusRes }
        _ = AXUIElementPerformAction(candidate.win, kAXRaiseAction as CFString)
        if isSidebarRowSelected(candidate.row) {
            return ActionResultDTO(ok: true, action: "jump-session", detail: "already_selected_sidebar_session", app: appName, pid: pid, path: nil)
        }
        if selectSidebarSessionInBackground(win: candidate.win, sessionTitle: wanted, allowClickFallback: true),
           currentSessionMatchState(in: candidate.win, sessionTitle: wanted).isMatched {
            return ActionResultDTO(ok: true, action: "jump-session", detail: "ax_pressed_sidebar_session", app: appName, pid: pid, path: nil)
        }
        return ActionResultDTO(ok: false, action: "jump-session", detail: "session_switch_not_confirmed", app: appName, pid: pid, path: nil)
    }

    /// 精准跳转到指定 App 的目标窗口或侧边栏具体会话（目标 App 未启动时自动拉起并等待窗口就绪后再切会话）
    static func jumpToSession(appName: String, sessionTitle: String?) -> ActionResultDTO {
        if WindowInspector.resolveApp(name: appName, pid: nil) == nil {
            let launch = Process()
            launch.executableURL = URL(fileURLWithPath: "/usr/bin/open")
            launch.arguments = ["-a", appName]
            try? launch.run()
            launch.waitUntilExit()

            let deadline = Date().addingTimeInterval(5.0)
            while Date() < deadline {
                if let app = WindowInspector.resolveApp(name: appName, pid: nil) {
                    let axApp = AXUIElementCreateApplication(app.processIdentifier)
                    var winRef: CFTypeRef?
                    if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
                       let wins = winRef as? [AXUIElement], !wins.isEmpty {
                        usleep(450_000) // 等待 Electron 侧边栏渲染
                        break
                    }
                }
                usleep(200_000)
            }
        }

        guard let wanted = sessionTitle?.trimmingCharacters(in: .whitespacesAndNewlines), !wanted.isEmpty else {
            return DesktopActor.focus(appName: appName, pid: nil, titleContains: nil)
        }
        guard let app = WindowInspector.resolveApp(name: appName, pid: nil) else {
            return ActionResultDTO(ok: false, action: "jump-session", detail: "app_not_running", app: appName, pid: nil, path: nil)
        }
        return jumpToRunningAppSession(appName: app.localizedName ?? appName, pid: app.processIdentifier, sessionTitle: wanted)
    }

    private static func dumpElement(_ elem: AXUIElement, depth: Int, maxDepth: Int, budget: inout Int, onlyInteractive: Bool) -> AXNodeDTO? {
        guard budget > 0 else { return nil }
        let role = stringAttr(elem, kAXRoleAttribute) ?? "AXUnknown"
        let subrole = stringAttr(elem, kAXSubroleAttribute)
        let title = nonEmpty(stringAttr(elem, kAXTitleAttribute))
        let desc = nonEmpty(stringAttr(elem, kAXDescriptionAttribute))
        let placeholder = nonEmpty(stringAttr(elem, "AXPlaceholderValue"))
        let rawValue = stringAttr(elem, kAXValueAttribute)
        let valuePreview = rawValue.flatMap { nonEmpty(truncate($0, limit: 120)) }
        let valueLength = rawValue?.count
        let focused = boolAttr(elem, kAXFocusedAttribute)
        let enabled = boolAttr(elem, kAXEnabledAttribute)
        let frame = frameAttr(elem)

        var dumpedChildren: [AXNodeDTO] = []
        if depth < maxDepth {
            for child in childrenOf(elem) {
                guard budget > 0 else { break }
                if let sub = dumpElement(child, depth: depth + 1, maxDepth: maxDepth, budget: &budget, onlyInteractive: onlyInteractive) {
                    dumpedChildren.append(sub)
                }
            }
        }

        let keepSelf = !onlyInteractive
            || depth == 0
            || interactiveRoles.contains(role)
            || focused == true
            || !dumpedChildren.isEmpty
        guard keepSelf else { return nil }

        budget -= 1
        return AXNodeDTO(
            role: role,
            subrole: subrole,
            title: title,
            description: desc,
            placeholder: placeholder,
            valuePreview: valuePreview,
            valueLength: valueLength,
            focused: focused,
            enabled: enabled,
            frame: frame,
            children: dumpedChildren.isEmpty ? nil : dumpedChildren
        )
    }

    static func truncate(_ text: String, limit: Int) -> String {
        let single = text.replacingOccurrences(of: "\r\n", with: "\n")
        if single.count <= limit { return single }
        return String(single.prefix(max(limit - 1, 1))) + "…"
    }

    private static func nonEmpty(_ text: String?) -> String? {
        guard let t = text?.trimmingCharacters(in: .whitespacesAndNewlines), !t.isEmpty else { return nil }
        return t
    }

    private static func stringAttr(_ elem: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, attr as CFString, &ref) == .success, let value = ref else {
            return nil
        }
        return value as? String
    }

    private static func boolAttr(_ elem: AXUIElement, _ attr: String) -> Bool? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, attr as CFString, &ref) == .success, let value = ref else {
            return nil
        }
        return (value as? NSNumber)?.boolValue
    }

    private static func frameAttr(_ elem: AXUIElement) -> RectDTO? {
        var posRef: CFTypeRef?
        var sizeRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, kAXPositionAttribute as CFString, &posRef) == .success,
              AXUIElementCopyAttributeValue(elem, kAXSizeAttribute as CFString, &sizeRef) == .success,
              let posVal = posRef, let sizeVal = sizeRef else {
            return nil
        }
        var point = CGPoint.zero
        var size = CGSize.zero
        guard AXValueGetValue(posVal as! AXValue, .cgPoint, &point),
              AXValueGetValue(sizeVal as! AXValue, .cgSize, &size) else {
            return nil
        }
        return RectDTO(CGRect(origin: point, size: size))
    }

    private static func isEditableTextInput(_ elem: AXUIElement, role: String) -> Bool {
        if role == "AXTextArea" || role == "AXTextField" {
            var settable: DarwinBoolean = false
            if AXUIElementIsAttributeSettable(elem, kAXValueAttribute as CFString, &settable) == .success {
                return settable.boolValue || boolAttr(elem, "AXEditable") == true
            }
            return true
        }
        // Electron/Chromium contenteditable 富文本聊天框（ProseMirror / TipTap / Lexical）
        if role == "AXGroup" || role == "AXWebArea" {
            let roleDesc = (stringAttr(elem, kAXRoleDescriptionAttribute) ?? "").lowercased()
            if roleDesc.contains("text entry") || roleDesc.contains("文本输入") || boolAttr(elem, "AXEditable") == true {
                return true
            }
        }
        return false
    }

    /// 通过 macOS 原生菜单栏（kAXMenuBarAttribute）点击指定菜单项（如 "New Tab" / "新建标签页"），不受自定义快捷键影响
    static func pressMenuBarItem(pid: pid_t, titles: [String]) -> Bool {
        let axApp = AXUIElementCreateApplication(pid)
        var barRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(axApp, kAXMenuBarAttribute as CFString, &barRef) == .success,
              let bar = barRef else {
            return false
        }
        let wantedLower = titles.map { $0.lowercased() }
        func searchMenu(_ elem: AXUIElement, depth: Int) -> AXUIElement? {
            guard depth <= 4 else { return nil }
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if role == "AXMenuItem" {
                let t = (stringAttr(elem, kAXTitleAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if !t.isEmpty && wantedLower.contains(where: { t == $0 || t.hasPrefix($0) }) {
                    if boolAttr(elem, kAXEnabledAttribute) != false {
                        return elem
                    }
                }
            }
            for child in childrenOf(elem) {
                if let hit = searchMenu(child, depth: depth + 1) {
                    return hit
                }
            }
            return nil
        }
        if let item = searchMenu(bar as! AXUIElement, depth: 0) {
            return AXUIElementPerformAction(item, kAXPressAction as CFString) == .success
        }
        return false
    }

    /// 切到目标终端 App（Terminal / iTerm / Wave / Warp / Ghostty 等），自动新开标签页并执行续聊命令（自动保护原剪贴板）
    static func openTerminalNewTabAndRun(appName: String, command: String) -> ActionResultDTO {
        let lower = appName.lowercased()
        let escaped = command
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")

        if lower == "terminal" {
            let script = "tell application \"Terminal\"\nactivate\ndo script \"\(escaped)\"\nend tell"
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            proc.arguments = ["-e", script]
            try? proc.run()
            proc.waitUntilExit()
            return ActionResultDTO(ok: proc.terminationStatus == 0, action: "terminal-run", detail: "terminal_applescript", app: appName, pid: nil, path: nil)
        }

        if lower == "iterm" || lower == "iterm2" {
            let script = """
            tell application "iTerm"
                activate
                if (count of windows) = 0 then
                    create window with default profile command "\(escaped)"
                else
                    tell current window
                        create tab with default profile command "\(escaped)"
                    end tell
                end if
            end tell
            """
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            proc.arguments = ["-e", script]
            try? proc.run()
            proc.waitUntilExit()
            return ActionResultDTO(ok: proc.terminationStatus == 0, action: "terminal-run", detail: "iterm_applescript", app: appName, pid: nil, path: nil)
        }

        // 先拉起/聚焦目标终端窗口
        let focusRes = jumpToSession(appName: appName, sessionTitle: nil)
        guard focusRes.ok, let pid = focusRes.pid else { return focusRes }
        usleep(260_000)

        // Wave Terminal（Electron）专项安全链路：
        // 1) 必须先确认真正打开了新标签页或新窗口（对比 AXWebArea 标题变化或窗口数增加）；
        // 2) macOS 下 Wave 新标签是点顶部「+」按钮或 Cmd+T（绝不发 Alt+T，避免打出 † 字符）；
        // 3) 若无法确认新标签/新窗口已打开，立刻安全中止，绝不向用户当前正在跑任务的终端窗格乱输命令！
        if lower == "wave" {
            return openWaveNewTabAndRun(appName: appName, pid: pid, command: command)
        }

        // Warp / Ghostty / WezTerm / Kitty / Alacritty 等标准 macOS 终端
        let openedViaMenu = pressMenuBarItem(
            pid: pid,
            titles: ["New Tab", "新建标签页", "New Terminal", "新建终端", "New Window", "新建窗口"]
        )
        if !openedViaMenu {
            _ = DesktopActor.sendKey("cmd+t")
        }
        usleep(750_000)
        let pasteRes = DesktopActor.pasteText(command, preserveClipboard: true)
        usleep(160_000)
        let retRes = DesktopActor.sendKey("return")
        let ok = pasteRes.ok && retRes.ok
        return ActionResultDTO(
            ok: ok,
            action: "terminal-run",
            detail: openedViaMenu ? "new_tab_menu_and_run" : "new_tab_shortcut_and_run",
            app: appName,
            pid: pid,
            path: nil
        )
    }

    private struct WaveTabSnapshot {
        let windowCount: Int
        let webAreaTitles: [String]
        let visibleWebAreaTitle: String?
        let plusButtonX: Double?
    }

    private static func openWaveNewTabAndRun(appName: String, pid: pid_t, command: String) -> ActionResultDTO {
        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)

        let before = captureWaveTabSnapshot(pid: pid)

        func waveNewTabConfirmed(_ now: WaveTabSnapshot) -> Bool {
            // 1) 新建了独立窗口
            if now.windowCount > before.windowCount { return true }
            // 2) 窗口内新增了 WebContentsView / AXWebArea（Wave 会保留旧标签的离屏 AXWebArea）
            if now.webAreaTitles.count > before.webAreaTitles.count { return true }
            if Set(now.webAreaTitles) != Set(before.webAreaTitles), !now.webAreaTitles.isEmpty { return true }
            // 3) 当前可见 AXWebArea 标题变化（例如 "Wave Terminal - T1" -> "Wave Terminal - T2"）
            if let cur = now.visibleWebAreaTitle, !cur.isEmpty {
                if let prev = before.visibleWebAreaTitle, !prev.isEmpty {
                    if cur != prev { return true }
                } else if before.windowCount == 0 {
                    return true
                }
            }
            // 4) 顶部标签栏「+」按钮明显右移（说明新增了标签）
            if let curX = now.plusButtonX, let prevX = before.plusButtonX, curX > prevX + 20.0 {
                return true
            }
            return false
        }

        func waitUntilConfirmed(timeout: TimeInterval) -> WaveTabSnapshot? {
            let deadline = Date().addingTimeInterval(timeout)
            while Date() < deadline {
                let snap = captureWaveTabSnapshot(pid: pid)
                if waveNewTabConfirmed(snap) { return snap }
                // Wave 新建标签会创建全新 WebContentsView，期间刷新一次 AXManualAccessibility 确保新视图立刻暴露标题
                if snap.webAreaTitles.isEmpty {
                    _ = AXUIElementSetAttributeValue(appElem, "AXManualAccessibility" as CFString, kCFBooleanTrue)
                }
                usleep(120_000)
            }
            let snap = captureWaveTabSnapshot(pid: pid)
            return waveNewTabConfirmed(snap) ? snap : nil
        }

        var openMethod = "none"
        var confirmedSnap: WaveTabSnapshot?

        if before.windowCount == 0 {
            // Wave 正在运行但没有可见窗口：只执行一次新建窗口动作，不级联重发
            if pressMenuBarItem(pid: pid, titles: ["New Window", "新建窗口"]) {
                openMethod = "wave_menu_new_window"
            } else {
                _ = DesktopActor.sendKey("cmd+shift+n")
                openMethod = "wave_shortcut_new_window"
            }
            confirmedSnap = waitUntilConfirmed(timeout: 3.5)
            if confirmedSnap == nil { openMethod = "none" }
        } else {
            // Wave 已有窗口：只执行一次 macOS 原生 Cmd+T（绝不级联 New Window 或重复发键，彻底杜绝多开标签/多开窗口）
            if WindowInspector.resolveApp(name: appName, pid: pid)?.isActive != true {
                _ = DesktopActor.focus(appName: appName, pid: pid, titleContains: nil)
                usleep(160_000)
            }
            _ = DesktopActor.sendKey("cmd+t")
            if let snap = waitUntilConfirmed(timeout: 3.5) {
                openMethod = "wave_cmd_t_tab"
                confirmedSnap = snap
            }
        }

        // 硬安全闸：未能通过 AX 实证确认打开了新标签或新窗口时，立刻中止，绝不往原终端写字
        guard openMethod != "none", confirmedSnap != nil else {
            return ActionResultDTO(
                ok: false,
                action: "terminal-run",
                detail: "wave_new_tab_not_confirmed",
                app: appName,
                pid: pid,
                path: nil
            )
        }

        // 等待新标签自身可见 AXWebArea 内的 xterm 终端输入框就绪；若用户配置了空标签预设，则补一次 Cmd+N 新建终端块
        func waitForVisibleTabTerminalInput(timeout: TimeInterval) -> Bool {
            let deadline = Date().addingTimeInterval(timeout)
            while Date() < deadline {
                if let win = activeWindow(pid: pid) {
                    let scope = visibleWebArea(in: win) ?? win
                    if countTerminalInputs(in: scope) > 0 {
                        return true
                    }
                }
                usleep(100_000)
            }
            return false
        }

        if !waitForVisibleTabTerminalInput(timeout: 1.2) {
            _ = DesktopActor.sendKey("cmd+n")
            _ = waitForVisibleTabTerminalInput(timeout: 1.0)
        }

        // 等待新终端 zsh/bash 提示符初始化完成，避免抢在 rc 加载前丢字符
        usleep(700_000)

        // 粘贴前确认 Wave 仍是前台焦点，防止中途焦点漂移
        if WindowInspector.resolveApp(name: appName, pid: pid)?.isActive != true {
            _ = DesktopActor.focus(appName: appName, pid: pid, titleContains: nil)
            usleep(120_000)
        }

        let pasteRes = DesktopActor.pasteText(command, preserveClipboard: true)
        usleep(180_000)
        let retRes = DesktopActor.sendKey("return")
        let ok = pasteRes.ok && retRes.ok
        return ActionResultDTO(
            ok: ok,
            action: "terminal-run",
            detail: "\(openMethod)_and_run",
            app: appName,
            pid: pid,
            path: nil
        )
    }

    private static func axWindows(pid: pid_t) -> [AXUIElement] {
        let appElem = AXUIElementCreateApplication(pid)
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &ref) == .success,
              let list = ref as? [AXUIElement] else {
            return []
        }
        return list
    }

    private static func activeWindow(pid: pid_t) -> AXUIElement? {
        let appElem = AXUIElementCreateApplication(pid)
        for attr in [kAXFocusedWindowAttribute, kAXMainWindowAttribute] {
            var ref: CFTypeRef?
            if AXUIElementCopyAttributeValue(appElem, attr as CFString, &ref) == .success, let w = ref {
                return (w as! AXUIElement)
            }
        }
        return axWindows(pid: pid).first
    }

    /// 收集窗口下全部 AXWebArea（不因命中首个离屏标签就提前停止）
    private static func collectWebAreas(in win: AXUIElement) -> [(elem: AXUIElement, title: String?, frame: RectDTO?)] {
        var areas: [(elem: AXUIElement, title: String?, frame: RectDTO?)] = []
        var visited = 0
        func walk(_ elem: AXUIElement, depth: Int) {
            guard depth <= 14, visited < 800 else { return }
            visited += 1
            if stringAttr(elem, kAXRoleAttribute) == "AXWebArea" {
                areas.append((elem, nonEmpty(stringAttr(elem, kAXTitleAttribute)), frameAttr(elem)))
                return // 不继续深入网页 DOM，避免浪费预算，直接扫描同级其他标签 WebContentsView
            }
            for c in childrenOf(elem) {
                walk(c, depth: depth + 1)
            }
        }
        walk(win, depth: 0)
        return areas
    }

    /// 返回当前可见（非离屏）的 AXWebArea
    private static func visibleWebArea(in win: AXUIElement) -> AXUIElement? {
        let areas = collectWebAreas(in: win)
        guard !areas.isEmpty else { return nil }
        if let wf = frameAttr(win) {
            if let onScreen = areas.last(where: { item in
                guard let f = item.frame else { return false }
                return abs(f.x - wf.x) < 40.0 && abs(f.y - wf.y) < 40.0 && f.width > 100 && f.height > 100
            }) {
                return onScreen.elem
            }
        }
        return areas.last?.elem
    }

    private static func captureWaveTabSnapshot(pid: pid_t) -> WaveTabSnapshot {
        let wins = axWindows(pid: pid)
        guard let win = activeWindow(pid: pid) else {
            return WaveTabSnapshot(windowCount: wins.count, webAreaTitles: [], visibleWebAreaTitle: nil, plusButtonX: nil)
        }
        let areas = collectWebAreas(in: win)
        let titles = areas.compactMap { $0.title }
        let visArea = visibleWebArea(in: win)
        let visTitle = visArea.flatMap { nonEmpty(stringAttr($0, kAXTitleAttribute)) }
        let plusX = findWavePlusTabButton(in: visArea ?? win, winTop: frameAttr(win)?.y ?? 0).flatMap { frameAttr($0)?.x }
        return WaveTabSnapshot(
            windowCount: wins.count,
            webAreaTitles: titles,
            visibleWebAreaTitle: visTitle,
            plusButtonX: plusX
        )
    }

    private static func findWavePlusTabButton(in root: AXUIElement, winTop: Double) -> AXUIElement? {
        let maxTopBarY = winTop + 64.0
        var targetBtn: AXUIElement?
        var visited = 0
        func walk(_ elem: AXUIElement, depth: Int) {
            guard targetBtn == nil, depth <= 16, visited < 2000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if role == "AXButton" {
                let title = (stringAttr(elem, kAXTitleAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let desc = (stringAttr(elem, kAXDescriptionAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let isPlus = (title == "+" || title.lowercased() == "new tab" || desc == "new tab")
                if isPlus, let f = frameAttr(elem), f.y <= maxTopBarY, f.width > 0, f.height > 0 {
                    targetBtn = elem
                    return
                }
            }
            for c in childrenOf(elem) {
                walk(c, depth: depth + 1)
            }
        }
        walk(root, depth: 0)
        return targetBtn
    }

    private static func pressWavePlusTabButton(in win: AXUIElement) -> Bool {
        let scope = visibleWebArea(in: win) ?? win
        let winTop = frameAttr(win)?.y ?? 0
        guard let btn = findWavePlusTabButton(in: scope, winTop: winTop) else { return false }
        return AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success
    }

    private static func countTerminalInputs(in win: AXUIElement) -> Int {
        var count = 0
        var visited = 0
        func walk(_ elem: AXUIElement, depth: Int) {
            guard depth <= 24, visited < 4000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if role == "AXTextField" || role == "AXTextArea" {
                count += 1
            }
            for c in childrenOf(elem) {
                walk(c, depth: depth + 1)
            }
        }
        walk(win, depth: 0)
        return count
    }

    struct RetractResidueResultDTO: Codable, Equatable {
        let ok: Bool
        let action: String
        let state: String
        let detail: String
        let app: String
        let pid: Int32
        let session: String
        let receiptId: String
        let claimToken: String
        let dryRun: Bool
        let alreadyEmpty: Bool
        let deleted: Bool
        let verifiedEmpty: Bool
        let selectionVerified: Bool
        let targetInBackground: Bool
        let focusStolen: Bool
        let composerCandidateCount: Int?
        let focusedElementMatchesComposer: Bool?
        let observedLength: Int?
        let observedSha256: String?
        let observedTopLength: Int?
        let observedTopSha256: String?
        let observedParagraphLengths: [Int]?
        let observedNumberOfCharacters: Int?
        let observedSelectedRange: String?
        let observedSelectedTextLength: Int?
        let claimFile: String?
        var originalSessionRestored: Bool? = nil
        var restoreDetail: String? = nil
    }

    private static func isValidSha256Hex(_ value: String) -> Bool {
        guard value.count == 64 else { return false }
        return value.unicodeScalars.allSatisfy { sc in
            (sc.value >= 48 && sc.value <= 57) || (sc.value >= 97 && sc.value <= 102)
        }
    }

    private static func isValidClaimToken(_ value: String) -> Bool {
        guard value.count >= 4, value.count <= 96 else { return false }
        return value.unicodeScalars.allSatisfy { sc in
            let v = sc.value
            return (v >= 48 && v <= 57) || (v >= 65 && v <= 90) || (v >= 97 && v <= 122)
                || v == 45 || v == 95 || v == 46
        }
    }

    private static func intAttr(_ elem: AXUIElement, _ attr: String) -> Int? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, attr as CFString, &ref) == .success, let value = ref else {
            return nil
        }
        return (value as? NSNumber)?.intValue
    }

    private static func selectedRangeAttr(_ elem: AXUIElement) -> CFRange? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, "AXSelectedTextRange" as CFString, &ref) == .success,
              let val = ref else {
            return nil
        }
        var range = CFRange(location: -1, length: -1)
        guard AXValueGetValue(val as! AXValue, .cfRange, &range), range.location >= 0, range.length >= 0 else {
            return nil
        }
        return range
    }

    private static func isElementOrNonEditableDescendant(_ candidate: AXUIElement, of root: AXUIElement) -> Bool {
        if CFEqual(candidate, root) { return true }
        let candRole = stringAttr(candidate, kAXRoleAttribute) ?? ""
        if isEditableTextInput(candidate, role: candRole) { return false }
        var cur = candidate
        for _ in 0..<8 {
            var pRef: CFTypeRef?
            guard AXUIElementCopyAttributeValue(cur, kAXParentAttribute as CFString, &pRef) == .success,
                  let p = pRef else {
                return false
            }
            let parentElem = p as! AXUIElement
            if CFEqual(parentElem, root) { return true }
            cur = parentElem
        }
        return false
    }

    private static func createSingleUseRetractClaim(path: String, payload: [String: Any]) -> Bool {
        let url = URL(fileURLWithPath: path)
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) else {
            return false
        }
        let fd = open(path, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { return false }
        var ok = true
        data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return }
            var remaining = data.count
            var offset = 0
            while remaining > 0 {
                let n = write(fd, base.advanced(by: offset), remaining)
                if n <= 0 { ok = false; break }
                offset += n
                remaining -= n
            }
        }
        _ = fsync(fd)
        _ = close(fd)
        if !ok {
            _ = unlink(path)
            return false
        }
        return true
    }

    private static func updateRetractClaimAtomically(path: String, payload: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted, .sortedKeys]) else {
            return
        }
        let tmpPath = path + ".tmp.\(getpid()).\(UUID().uuidString.prefix(8))"
        let fd = open(tmpPath, O_CREAT | O_WRONLY | O_TRUNC | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { return }
        var ok = true
        data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return }
            var remaining = data.count
            var offset = 0
            while remaining > 0 {
                let n = write(fd, base.advanced(by: offset), remaining)
                if n <= 0 { ok = false; break }
                offset += n
                remaining -= n
            }
        }
        _ = fsync(fd)
        _ = close(fd)
        if ok {
            _ = chmod(tmpPath, 0o600)
            if rename(tmpPath, path) != 0 {
                _ = unlink(tmpPath)
            }
        } else {
            _ = unlink(tmpPath)
        }
    }

    /// 受保护精确残文撤回（无通用清空开关、无硬编码私人数据、原单绑定 + 零归一化逐字节比对 + 唯一输入框 + 严格焦点 + 可核验全选选区 + 单次规范租约）：
    /// - 绝不切窗、绝不抢焦点、绝不碰剪贴板、绝不切会话、绝不依赖全局键鼠空闲；
    /// - 任何两个可用输入框、焦点查询失败、选区未核验、仅选中局部、内容/投影/结构不匹配、有附件、有其他草稿、用户切入前台或租约已占用一律停手零删除；
    /// - 后台预检一旦失效，连点击与选择都立即停手；
    /// - 一次性租约固定绑定 `<claimDir>/<receiptId>.json`，换文件名或换 token 均不可重复消费。
    static func retractExactResidue(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String,
        receiptId: String,
        conversationId: String,
        messageId: String,
        expectedFullSha256: String,
        expectedSha256: String,
        expectedTextLen: Int,
        expectedTopSha256: String,
        expectedParagraphLengths: [Int],
        claimDir: String,
        claimToken: String,
        reauthorizedFocusAbort: String? = nil,
        reauthorizedStartCaret: Bool = false,
        visitInBackground: Bool = false,
        dryRun: Bool = false,
        requireBackground: Bool = true,
        deadline: Date? = nil,
        shouldCancel: (() -> Bool)? = nil
    ) -> RetractResidueResultDTO {
        let cleanReceipt = receiptId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanConv = conversationId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanMsg = messageId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanSess = sessionTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanToken = claimToken.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanClaimDir = claimDir.trimmingCharacters(in: .whitespacesAndNewlines)
        let originalClaim = (cleanClaimDir as NSString).appendingPathComponent("\(cleanReceipt).json")
        let retry = reauthorizedFocusAbort != nil
        let canonicalClaimPath: String? = cleanClaimDir.isEmpty ? nil : (retry
            ? (cleanClaimDir as NSString).appendingPathComponent("\(cleanReceipt).focus-retry.json")
            : originalClaim)

        func makeResult(
            ok: Bool,
            state: String,
            detail: String,
            alreadyEmpty: Bool = false,
            deleted: Bool = false,
            verifiedEmpty: Bool = false,
            selectionVerified: Bool = false,
            inBg: Bool = false,
            focusStolen: Bool = false,
            composerCount: Int? = nil,
            focusedMatch: Bool? = nil,
            obsLen: Int? = nil,
            obsSha: String? = nil,
            obsTopLen: Int? = nil,
            obsTopSha: String? = nil,
            obsParaLens: [Int]? = nil,
            obsNumChars: Int? = nil,
            obsSelRange: String? = nil,
            obsSelLen: Int? = nil
        ) -> RetractResidueResultDTO {
            RetractResidueResultDTO(
                ok: ok,
                action: "retract-residue",
                state: state,
                detail: detail,
                app: appName,
                pid: pid,
                session: sessionTitle,
                receiptId: cleanReceipt,
                claimToken: cleanToken,
                dryRun: dryRun,
                alreadyEmpty: alreadyEmpty,
                deleted: deleted,
                verifiedEmpty: verifiedEmpty,
                selectionVerified: selectionVerified,
                targetInBackground: inBg,
                focusStolen: focusStolen,
                composerCandidateCount: composerCount,
                focusedElementMatchesComposer: focusedMatch,
                observedLength: obsLen,
                observedSha256: obsSha,
                observedTopLength: obsTopLen,
                observedTopSha256: obsTopSha,
                observedParagraphLengths: obsParaLens,
                observedNumberOfCharacters: obsNumChars,
                observedSelectedRange: obsSelRange,
                observedSelectedTextLength: obsSelLen,
                claimFile: canonicalClaimPath
            )
        }

        let normExpFullSha = expectedFullSha256.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let normExpSha = expectedSha256.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let normExpTopSha = expectedTopSha256.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard isValidReceiptId(cleanReceipt),
              !cleanConv.isEmpty,
              !cleanMsg.isEmpty,
              !cleanSess.isEmpty,
              expectedTextLen > 0,
              isValidSha256Hex(normExpFullSha),
              isValidSha256Hex(normExpSha),
              isValidSha256Hex(normExpTopSha),
              !expectedParagraphLengths.isEmpty,
              expectedParagraphLengths.allSatisfy({ $0 >= 0 }) else {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "invalid_retract_spec")
        }
        let expectedParaJoinedLen = expectedParagraphLengths.reduce(0, +) + max(0, expectedParagraphLengths.count - 1)
        guard expectedParaJoinedLen == expectedTextLen else {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "invalid_retract_paragraph_length_sum")
        }
        guard !cleanClaimDir.isEmpty, let claimPath = canonicalClaimPath else {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "missing_claim_dir")
        }
        // 再授权须绑定未变的旧记录。即便这次也失焦，只可消费同一个固定的追加记录。
        func priorAbortVerified() -> Bool {
            guard let digest = reauthorizedFocusAbort else { return true }
            struct Abort: Decodable {
                let version: Int
                let receiptId, messageId, conversationId, expectedSha256, claimToken, state, detail: String
                let targetInBackground, deleted, verifiedEmpty, selectionVerified: Bool
            }
            guard cleanReceipt.count == 32, requireBackground, isValidSha256Hex(digest),
                  let attrs = try? FileManager.default.attributesOfItem(atPath: originalClaim),
                  attrs[.type] as? FileAttributeType == .typeRegular,
                  attrs[.posixPermissions] as? Int == 0o600,
                  let bytes = try? Data(contentsOf: URL(fileURLWithPath: originalClaim)),
                  let json = String(data: bytes, encoding: .utf8), sha256Hex(json) == digest,
                  let prev = try? JSONDecoder().decode(Abort.self, from: bytes) else { return false }
            return prev.version == 2 && prev.state == "aborted_before_delete"
                && prev.detail == "retract_aborted_focus_changed" && prev.receiptId == cleanReceipt
                && prev.messageId == cleanMsg && prev.conversationId == cleanConv
                && prev.expectedSha256 == normExpSha && prev.targetInBackground
                && !prev.deleted && !prev.verifiedEmpty && !prev.selectionVerified
                && isValidClaimToken(prev.claimToken) && prev.claimToken != cleanToken
        }
        // 只接受用户对当前页、当前中止记录重新确认的开头空光标。禁止跨页沿用。
        guard (!reauthorizedStartCaret || (retry && !visitInBackground)), priorAbortVerified() else {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "retract_focus_abort_proof_invalid")
        }
        if !dryRun || retry {
            guard isValidClaimToken(cleanToken) else {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "invalid_claim_token")
            }
            if FileManager.default.fileExists(atPath: claimPath) {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_retract_already_consumed")
            }
        }
        if let cancel = shouldCancel, cancel() {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_cancelled")
        }
        if let dl = deadline, Date() >= dl {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_timeout")
        }

        let inBgInit = isTargetProvenInBackground(pid: pid)
        if requireBackground && !inBgInit {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_target_in_foreground", inBg: false)
        }

        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)

        func locateUniqueTargetWindow() -> (win: AXUIElement?, detail: String?) {
            var windowsRef: CFTypeRef?
            guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
                  let windows = windowsRef as? [AXUIElement], !windows.isEmpty else {
                return (nil, "no_ax_windows")
            }
            let candidates: [AXUIElement]
            if let wf = windowTitle?.trimmingCharacters(in: .whitespacesAndNewlines), !wf.isEmpty {
                candidates = windows.filter { windowMatchesTitleFilter(in: $0, filter: wf) }
            } else {
                candidates = windows.filter {
                    if case .matched = currentSessionMatchState(in: $0, sessionTitle: cleanSess) {
                        return true
                    }
                    return false
                }
            }
            guard candidates.count == 1, let win = candidates.first else {
                return (nil, candidates.isEmpty ? "preflight_session_not_matched" : "preflight_window_not_unique")
            }
            if boolAttr(win, kAXMinimizedAttribute) == true {
                return (nil, "preflight_window_hidden_no_flash")
            }
            guard currentSessionMatchState(in: win, sessionTitle: cleanSess).isMatched else {
                return (nil, "preflight_session_not_matched")
            }
            return (win, nil)
        }

        let initWin = locateUniqueTargetWindow()
        // 已授权的失焦恢复若遇到宿主换页，只能在原页可安全恢复时临时访问目标。
        // 不改变 dry-run 的只读语义。切换后在同一 PID 锁中重新绑定窗口、正文及原记录。
        if initWin.win == nil, retry, visitInBackground, !dryRun, requireBackground, windowTitle == nil,
           initWin.detail == "preflight_session_not_matched" {
            var ref: CFTypeRef?
            guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &ref) == .success,
                  let wins = ref as? [AXUIElement], wins.count == 1, let win = wins.first,
                  NSRunningApplication(processIdentifier: pid)?.isHidden == false,
                  boolAttr(win, kAXMinimizedAttribute) == false,
                  isTargetProvenInBackground(pid: pid), !hasAnyDraftOrAttachment(in: win),
                  case .restorable(let original) = identifyRestorableOriginalSession(in: win, excludingTarget: cleanSess),
                  case .switchable(let row) = currentSessionMatchState(in: win, sessionTitle: cleanSess),
                  currentSessionMatchState(in: win, sessionTitle: original.label).isMatched,
                  !hasAnyDraftOrAttachment(in: win), priorAbortVerified() else {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "retract_background_visit_blocked")
            }
            let switched = performBackgroundSidebarRowSwitch(pid: pid, targetWin: win, row: row,
                wantedSession: cleanSess, expectedPreviousSession: original.label,
                deadline: deadline, shouldCancel: shouldCancel)
            guard switched.switched else {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "retract_background_visit_unconfirmed")
            }
            func inTarget(_ checkOnly: Bool) -> RetractResidueResultDTO {
                guard isTargetProvenInBackground(pid: pid), let live = locateUniqueTargetWindow().win,
                      CFEqual(live, win), shouldCancel?() != true else {
                    return makeResult(ok: false, state: "aborted_before_delete", detail: "retract_background_visit_interrupted")
                }
                return retractExactResidue(appName: appName, pid: pid, windowTitle: nil, sessionTitle: cleanSess,
                    receiptId: cleanReceipt, conversationId: cleanConv, messageId: cleanMsg,
                    expectedFullSha256: normExpFullSha, expectedSha256: normExpSha, expectedTextLen: expectedTextLen,
                    expectedTopSha256: normExpTopSha, expectedParagraphLengths: expectedParagraphLengths,
                    claimDir: cleanClaimDir, claimToken: cleanToken, reauthorizedFocusAbort: reauthorizedFocusAbort,
                    visitInBackground: false, dryRun: checkOnly, requireBackground: true,
                    deadline: deadline, shouldCancel: shouldCancel)
            }
            usleep(300_000)
            var outcome = inTarget(true)
            if outcome.ok {
                usleep(180_000)
                let next = inTarget(true)
                if next.ok && next.alreadyEmpty == outcome.alreadyEmpty && next.observedSha256 == outcome.observedSha256 {
                    outcome = next.alreadyEmpty ? next : inTarget(false)
                } else {
                    outcome = makeResult(ok: false, state: "aborted_before_delete", detail: "retract_background_snapshot_changed")
                }
            }
            // 重新挂载时宿主可能把空光标放在开头。两次只读证据完全相同只允许切回；
            // 该分支不触碰选区，不能转换为删除授权，也不消费追加记录。
            var restoreReason = outcome.detail
            if outcome.dryRun && outcome.detail == "retract_aborted_selection_changed"
                && outcome.observedSelectedRange == "0,0" && outcome.observedSelectedTextLength == 0
                && outcome.observedSha256 == normExpSha && outcome.targetInBackground {
                usleep(180_000)
                if inTarget(true) == outcome { restoreReason = "preflight_draft_not_empty" }
            }
            if shouldCancel?() != true && isTargetProvenInBackground(pid: pid) {
                let restored = restoreOriginalSessionAfterBackgroundSwitch(pid: pid, targetWin: win, original: original,
                    targetSession: cleanSess, deliveryDetail: restoreReason)
                outcome.originalSessionRestored = restored.restored && restored.verified
                outcome.restoreDetail = restored.detail
            } else {
                outcome.originalSessionRestored = false
                outcome.restoreDetail = "restore_aborted_target_or_caller_changed"
            }
            return outcome
        }
        guard let targetWin = initWin.win else {
            return makeResult(ok: false, state: "aborted_before_delete", detail: initWin.detail ?? "preflight_session_not_matched", inBg: inBgInit)
        }

        struct InputCandidate {
            let elem: AXUIElement
            let role: String
            let frame: RectDTO
            let isSearchField: Bool
        }

        let targetWinFrame = frameAttr(targetWin)
        func collectWindowInputs(in win: AXUIElement) -> (composers: [InputCandidate], others: [InputCandidate]) {
            var composers: [InputCandidate] = []
            var others: [InputCandidate] = []
            var visited = 0
            func walk(_ elem: AXUIElement, depth: Int) {
                guard depth <= 50, visited < 25000 else { return }
                visited += 1
                let role = stringAttr(elem, kAXRoleAttribute) ?? ""
                if isInactiveHiddenWebArea(elem, role: role, windowFrame: targetWinFrame) { return }
                let enabled = boolAttr(elem, kAXEnabledAttribute) ?? true
                if isEditableTextInput(elem, role: role), enabled, let f = frameAttr(elem), f.width >= 100, f.height >= 16 {
                    let ph = ((stringAttr(elem, "AXPlaceholderValue") ?? "") + " " + (stringAttr(elem, kAXDescriptionAttribute) ?? "")).lowercased()
                    let isSearch = (role == "AXSearchField")
                        || (role == "AXTextField" && (ph.contains("search") || ph.contains("搜索") || ph.contains("filter")))
                    let cand = InputCandidate(elem: elem, role: role, frame: f, isSearchField: isSearch)
                    if isSearch {
                        others.append(cand)
                    } else {
                        composers.append(cand)
                    }
                }
                for child in childrenOf(elem).reversed() {
                    walk(child, depth: depth + 1)
                }
            }
            walk(win, depth: 0)
            return (composers, others)
        }

        var initInputs = collectWindowInputs(in: targetWin)
        if initInputs.composers.isEmpty {
            // 双页面/后台刚恢复窗口首次扫描可能尚未挂载完 AXWebArea；重新声明 AXManualAccessibility 后仅只读重扫一次，绝不放宽其余校验。
            ensureElectronAccessibility(appElem: appElem)
            usleep(220_000)
            if let cancel = shouldCancel, cancel() {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_cancelled", inBg: inBgInit, composerCount: 0)
            }
            if let dl = deadline, Date() >= dl {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_timeout", inBg: inBgInit, composerCount: 0)
            }
            if requireBackground && !isTargetProvenInBackground(pid: pid) {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_target_in_foreground", inBg: false, composerCount: 0)
            }
            initInputs = collectWindowInputs(in: targetWin)
        }
        if initInputs.composers.isEmpty {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "no_composer_found", inBg: inBgInit, composerCount: 0)
        }
        if initInputs.composers.count > 1 {
            return makeResult(
                ok: false,
                state: "aborted_before_delete",
                detail: "preflight_multiple_composers",
                inBg: inBgInit,
                composerCount: initInputs.composers.count
            )
        }
        let composer = initInputs.composers[0]

        for other in initInputs.others where !CFEqual(other.elem, composer.elem) {
            if hasInitialTextDraft(other.elem) != false || hasComposerAttachments(other.elem) {
                return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_other_input_not_empty", inBg: inBgInit, composerCount: 1)
            }
        }
        if hasComposerAttachments(composer.elem) {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "preflight_draft_has_attachments", inBg: inBgInit, composerCount: 1)
        }

        struct LiveProof {
            let matched: Bool
            let alreadyEmpty: Bool
            let mismatchDetail: String?
            let mergedRaw: String?
            let topRaw: String?
            let obsLen: Int?
            let obsSha: String?
            let obsTopLen: Int?
            let obsTopSha: String?
            let obsParaLens: [Int]?
        }

        // 零归一化逐字节原始比对（严禁 CR/LF、Unicode 或空白归一化！）
        func inspectLiveProof() -> LiveProof {
            let snap = readComposerSnapshot(composer.elem, normalizeLineEndings: false,
                retractTask: cleanReceipt.count == 32 ? cleanReceipt : nil)
            let rawTop = snap.topRaw
            let topLen = rawTop?.count
            let topSha = rawTop.map(sha256Hex)
            let paraLens = snap.rawParagraphs.isEmpty ? nil : snap.rawParagraphs.map { $0.count }

            switch snap.merge {
            case .unreadable:
                return LiveProof(
                    matched: false, alreadyEmpty: false, mismatchDetail: "preflight_retract_unreadable",
                    mergedRaw: nil, topRaw: rawTop, obsLen: nil, obsSha: nil,
                    obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                )
            case .contradiction(let reason):
                return LiveProof(
                    matched: false, alreadyEmpty: false, mismatchDetail: "preflight_retract_projection_contradiction:\(reason)",
                    mergedRaw: nil, topRaw: rawTop, obsLen: nil, obsSha: nil,
                    obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                )
            case .resolved(let merged):
                let mergedSha = sha256Hex(merged)
                if merged.isEmpty && hasInitialTextDraft(composer.elem) == false {
                    return LiveProof(
                        matched: false, alreadyEmpty: true, mismatchDetail: nil,
                        mergedRaw: "", topRaw: rawTop, obsLen: 0, obsSha: mergedSha,
                        obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                    )
                }
                if merged.count != expectedTextLen {
                    return LiveProof(
                        matched: false, alreadyEmpty: false, mismatchDetail: "preflight_retract_mismatch:len=\(merged.count)_expected=\(expectedTextLen)",
                        mergedRaw: merged, topRaw: rawTop, obsLen: merged.count, obsSha: mergedSha,
                        obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                    )
                }
                if mergedSha != normExpSha {
                    return LiveProof(
                        matched: false, alreadyEmpty: false, mismatchDetail: "preflight_retract_mismatch:sha256",
                        mergedRaw: merged, topRaw: rawTop, obsLen: merged.count, obsSha: mergedSha,
                        obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                    )
                }
                guard let gotTop = topSha, gotTop == normExpTopSha else {
                    return LiveProof(
                        matched: false, alreadyEmpty: false, mismatchDetail: "preflight_retract_mismatch:top_sha256",
                        mergedRaw: merged, topRaw: rawTop, obsLen: merged.count, obsSha: mergedSha,
                        obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                    )
                }
                guard let gotParas = paraLens, gotParas == expectedParagraphLengths else {
                    return LiveProof(
                        matched: false, alreadyEmpty: false, mismatchDetail: "preflight_retract_mismatch:paragraphs",
                        mergedRaw: merged, topRaw: rawTop, obsLen: merged.count, obsSha: mergedSha,
                        obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                    )
                }
                return LiveProof(
                    matched: true, alreadyEmpty: false, mismatchDetail: nil,
                    mergedRaw: merged, topRaw: rawTop, obsLen: merged.count, obsSha: mergedSha,
                    obsTopLen: topLen, obsTopSha: topSha, obsParaLens: paraLens
                )
            }
        }

        // 严格焦点核验：AXFocused 必须为 true，且应用级 AXFocusedUIElement 查询必须成功并精确命中该输入框（绝不把查询失败当成 true）
        func composerFocusedStrict() -> Bool {
            guard boolAttr(composer.elem, kAXFocusedAttribute) == true else { return false }
            var ref: CFTypeRef?
            guard AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &ref) == .success,
                  let focusedObj = ref else {
                return false
            }
            let focusedElem = focusedObj as! AXUIElement
            return isElementOrNonEditableDescendant(focusedElem, of: composer.elem)
        }

        struct SelectionSnapshot {
            let verified: Bool
            let reason: String?
            let numChars: Int?
            let rangeDesc: String?
            let selectedTextLen: Int?
        }

        // 未聚焦的 Chromium 编辑器重新挂载时可能只有范围，没有 AXSelectedText。
        // 只在开头空光标且明确返回 noValue 时交叉读取空范围、完整正文和范围位置。
        // 读失败与非空选区不能走这里。真正删除仍要求读出逐字匹配的选中文字。
        func readSelection(_ range: CFRange?, proof: LiveProof) -> String? {
            var ref: CFTypeRef?
            let status = AXUIElementCopyAttributeValue(composer.elem, "AXSelectedText" as CFString, &ref)
            if status == .success { return ref as? String }
            guard retry, status == .noValue, ref == nil, proof.matched, let top = proof.topRaw,
                  let range, range.location == 0, range.length == 0,
                  intAttr(composer.elem, "AXNumberOfCharacters") == top.utf16.count else { return nil }
            func readPrefix(_ length: Int) -> String? {
                var prefix = CFRange(location: 0, length: length)
                var value: CFTypeRef?
                guard let param = AXValueCreate(.cfRange, &prefix),
                      AXUIElementCopyParameterizedAttributeValue(composer.elem, "AXStringForRange" as CFString,
                                                                 param, &value) == .success else { return nil }
                return value as? String
            }
            guard let selection = readPrefix(0), selection.isEmpty,
                  let body = readPrefix(top.utf16.count), body.utf8.elementsEqual(top.utf8),
                  let again = selectedRangeAttr(composer.elem), again.location == 0, again.length == 0 else { return nil }
            return selection
        }

        // 删除前严格选区核验（绝不对未核实的选区发删除，严禁事件投出即推定全选，零归一化逐字节比对）
        func verifyFullSelection(against proof: LiveProof) -> SelectionSnapshot {
            let numChars = intAttr(composer.elem, "AXNumberOfCharacters")
            let selRange = selectedRangeAttr(composer.elem)
            let rangeDesc = selRange.map { "\($0.location),\($0.length)" }
            let selText = readSelection(selRange, proof: proof)
            let selLen = selText?.count

            guard let liveMerged = proof.mergedRaw, let liveTop = proof.topRaw else {
                return SelectionSnapshot(verified: false, reason: "missing_live_proof_text", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
            }
            let mergedUTF16 = liveMerged.utf16.count
            let topUTF16 = liveTop.utf16.count

            guard let sel = selText, !sel.isEmpty else {
                return SelectionSnapshot(verified: false, reason: "selected_text_empty_or_unreadable", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
            }
            let selSha = sha256Hex(sel)
            let matchesMerged = (selSha == normExpSha && sel.utf8.elementsEqual(liveMerged.utf8))
            let matchesTop = (selSha == normExpTopSha && sel.utf8.elementsEqual(liveTop.utf8))
            guard matchesMerged || matchesTop else {
                return SelectionSnapshot(verified: false, reason: "selected_text_partial_or_mismatch", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
            }
            if retry && (numChars == nil || selRange == nil) {
                return SelectionSnapshot(verified: false, reason: "missing_selection_range_or_count",
                                         numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
            }
            if let nc = numChars, nc != topUTF16 && nc != mergedUTF16 {
                return SelectionSnapshot(verified: false, reason: "number_of_chars_mismatch:\(nc)", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
            }
            if let rng = selRange {
                guard rng.location == 0 else {
                    return SelectionSnapshot(verified: false, reason: "selected_range_nonzero_location:\(rng.location)", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
                }
                guard rng.length == sel.utf16.count && (rng.length == topUTF16 || rng.length == mergedUTF16) else {
                    return SelectionSnapshot(verified: false, reason: "selected_range_length_mismatch:\(rng.length)", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
                }
                if let nc = numChars, rng.length != nc {
                    return SelectionSnapshot(verified: false, reason: "selected_range_not_all_chars:\(rng.length)_of_\(nc)", numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
                }
            }
            return SelectionSnapshot(verified: true, reason: nil, numChars: numChars, rangeDesc: rangeDesc, selectedTextLen: selLen)
        }

        let initialProof = inspectLiveProof()
        let initSel = verifyFullSelection(against: initialProof)
        let initFocused = composerFocusedStrict()

        if initialProof.alreadyEmpty {
            return makeResult(
                ok: true,
                state: "already_empty",
                detail: "already_empty_zero_delete",
                alreadyEmpty: true,
                deleted: false,
                verifiedEmpty: true,
                selectionVerified: false,
                inBg: isTargetProvenInBackground(pid: pid),
                composerCount: 1,
                focusedMatch: initFocused,
                obsLen: 0,
                obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen,
                obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens,
                obsNumChars: initSel.numChars,
                obsSelRange: initSel.rangeDesc,
                obsSelLen: initSel.selectedTextLen
            )
        }
        guard initialProof.matched else {
            return makeResult(
                ok: false,
                state: "aborted_before_delete",
                detail: initialProof.mismatchDetail ?? "preflight_retract_mismatch",
                inBg: isTargetProvenInBackground(pid: pid),
                composerCount: 1,
                focusedMatch: initFocused,
                obsLen: initialProof.obsLen,
                obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen,
                obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens,
                obsNumChars: initSel.numChars,
                obsSelRange: initSel.rangeDesc,
                obsSelLen: initSel.selectedTextLen
            )
        }

        // 固定一种经核对的初始空光标位置。默认仅限末尾，不在开头和末尾之间自动回退。
        func untouchedCaret() -> Bool {
            guard let n = initialProof.topRaw?.utf16.count,
                  let r = selectedRangeAttr(composer.elem), r.location == (reauthorizedStartCaret ? 0 : n), r.length == 0,
                  intAttr(composer.elem, "AXNumberOfCharacters") == n,
                  readSelection(r, proof: initialProof) == "" else { return false }
            return true
        }
        if retry && (initSel.selectedTextLen != 0 || !untouchedCaret()) {
            return makeResult(ok: false, state: "aborted_before_delete", detail: "retract_aborted_selection_changed",
                inBg: isTargetProvenInBackground(pid: pid), composerCount: 1, focusedMatch: initFocused,
                obsLen: initialProof.obsLen, obsSha: initialProof.obsSha, obsTopLen: initialProof.obsTopLen,
                obsTopSha: initialProof.obsTopSha, obsParaLens: initialProof.obsParaLens,
                obsNumChars: initSel.numChars, obsSelRange: initSel.rangeDesc, obsSelLen: initSel.selectedTextLen)
        }
        if dryRun {
            return makeResult(
                ok: true,
                state: "dry_run_ready",
                detail: "dry_run_retract_ready",
                alreadyEmpty: false,
                deleted: false,
                verifiedEmpty: false,
                selectionVerified: initSel.verified,
                inBg: isTargetProvenInBackground(pid: pid),
                composerCount: 1,
                focusedMatch: initFocused,
                obsLen: initialProof.obsLen,
                obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen,
                obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens,
                obsNumChars: initSel.numChars,
                obsSelRange: initSel.rangeDesc,
                obsSelLen: initSel.selectedTextLen
            )
        }

        guard SkyLightDriver.isAvailable, let targetWid = SkyLightDriver.windowID(of: targetWin) else {
            return makeResult(
                ok: false, state: "aborted_before_delete", detail: "preflight_skylight_unavailable",
                inBg: isTargetProvenInBackground(pid: pid), composerCount: 1, focusedMatch: initFocused,
                obsLen: initialProof.obsLen, obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen, obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens
            )
        }

        let pinnedTitle = stringAttr(targetWin, kAXTitleAttribute)
        let pinnedWebTitle = primaryWebAreaTitle(in: targetWin)

        var blockedDetail: String? = nil
        var lastSelSnap = initSel

        // 每步动作前全量复核（后台、窗口归属、唯一输入框、无附件、零归一化原始正文，按需叠加严格焦点与精确全选选区）
        func verifyPreActionSafety(requireFocus: Bool, requireSelection: Bool) -> Bool {
            if let cancel = shouldCancel, cancel() {
                blockedDetail = "preflight_cancelled"; return false
            }
            if let dl = deadline, Date() >= dl {
                blockedDetail = "preflight_timeout"; return false
            }
            if requireBackground && !isTargetProvenInBackground(pid: pid) {
                blockedDetail = "retract_aborted_user_took_foreground"; return false
            }
            let curWinCheck = locateUniqueTargetWindow()
            guard let curWin = curWinCheck.win, CFEqual(curWin, targetWin) else {
                blockedDetail = curWinCheck.detail ?? "retract_aborted_window_changed"; return false
            }
            if stringAttr(targetWin, kAXTitleAttribute) != pinnedTitle {
                blockedDetail = "retract_aborted_window_changed"; return false
            }
            if let pw = pinnedWebTitle, primaryWebAreaTitle(in: targetWin) != pw {
                blockedDetail = "retract_aborted_session_changed"; return false
            }
            let curInputs = collectWindowInputs(in: targetWin)
            guard curInputs.composers.count == 1, CFEqual(curInputs.composers[0].elem, composer.elem) else {
                blockedDetail = curInputs.composers.count > 1 ? "preflight_multiple_composers" : "retract_aborted_composer_changed"
                return false
            }
            for other in curInputs.others where !CFEqual(other.elem, composer.elem) {
                if hasInitialTextDraft(other.elem) != false || hasComposerAttachments(other.elem) {
                    blockedDetail = "preflight_other_input_not_empty"; return false
                }
            }
            if hasComposerAttachments(composer.elem) {
                blockedDetail = "retract_aborted_attachments_changed"; return false
            }
            let live = inspectLiveProof()
            guard live.matched else {
                blockedDetail = live.mismatchDetail ?? "retract_aborted_content_changed"
                return false
            }
            // 遍历长对话可能跨过用户切入、取消或旧记录变化，动作前再检查。
            if requireBackground && !isTargetProvenInBackground(pid: pid) {
                blockedDetail = "retract_aborted_user_took_foreground"; return false
            }
            if retry && (!priorAbortVerified() || shouldCancel?() == true || deadline.map({ Date() >= $0 }) == true) {
                blockedDetail = "retract_aborted_evidence_changed"; return false
            }
            if requireFocus && !composerFocusedStrict() {
                blockedDetail = "retract_aborted_focus_changed"; return false
            }
            if requireSelection {
                let selCheck = verifyFullSelection(against: live)
                lastSelSnap = selCheck
                guard selCheck.verified else {
                    blockedDetail = "retract_aborted_selection_unverified:\(selCheck.reason ?? "unknown")"
                    return false
                }
            }
            return true
        }

        // 进入任何窗口聚焦/点击/选择动作之前，先复核后台预检（失效则连点击与选择都立即停手）
        guard verifyPreActionSafety(requireFocus: false, requireSelection: false) else {
            return makeResult(
                ok: false, state: "aborted_before_delete", detail: blockedDetail ?? "retract_aborted_preflight",
                inBg: isTargetProvenInBackground(pid: pid), composerCount: 1, focusedMatch: composerFocusedStrict(),
                obsLen: initialProof.obsLen, obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen, obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens,
                obsNumChars: lastSelSnap.numChars, obsSelRange: lastSelSnap.rangeDesc, obsSelLen: lastSelSnap.selectedTextLen
            )
        }

        // 原子创建绑定失败单的唯一一次性租约（<claimDir>/<receiptId>.json，O_CREAT|O_EXCL|O_NOFOLLOW 0o600）
        var initialClaimPayload: [String: Any] = [
            "version": 2,
            "state": "claimed_before_action",
            "receiptId": cleanReceipt,
            "conversationId": cleanConv,
            "messageId": cleanMsg,
            "claimToken": cleanToken,
            "app": appName,
            "pid": Int(pid),
            "session": cleanSess,
            "expectedFullSha256": normExpFullSha,
            "expectedSha256": normExpSha,
            "expectedTextLen": expectedTextLen,
            "expectedTopSha256": normExpTopSha,
            "expectedParagraphLengths": expectedParagraphLengths,
            "claimedAt": Int(Date().timeIntervalSince1970),
        ]
        initialClaimPayload["priorFocusAbortSHA256"] = reauthorizedFocusAbort
        initialClaimPayload["reauthorizedStartCaret"] = reauthorizedStartCaret
        guard createSingleUseRetractClaim(path: claimPath, payload: initialClaimPayload) else {
            return makeResult(
                ok: false, state: "aborted_before_delete", detail: "preflight_retract_already_consumed",
                inBg: isTargetProvenInBackground(pid: pid), composerCount: 1, focusedMatch: composerFocusedStrict(),
                obsLen: initialProof.obsLen, obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen, obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens
            )
        }

        func abortClaimedBeforeDelete(_ detail: String) -> RetractResidueResultDTO {
            let stillBg = isTargetProvenInBackground(pid: pid)
            updateRetractClaimAtomically(path: claimPath, payload: [
                "version": 2,
                "state": "aborted_before_delete",
                "priorFocusAbortSHA256": reauthorizedFocusAbort ?? "",
                "reauthorizedStartCaret": reauthorizedStartCaret,
                "receiptId": cleanReceipt,
                "conversationId": cleanConv,
                "messageId": cleanMsg,
                "claimToken": cleanToken,
                "detail": detail,
                "expectedSha256": normExpSha,
                "deleted": false,
                "verifiedEmpty": false,
                "selectionVerified": lastSelSnap.verified,
                "targetInBackground": stillBg,
                "finishedAt": Int(Date().timeIntervalSince1970),
            ])
            return makeResult(
                ok: false, state: "aborted_before_delete", detail: detail,
                alreadyEmpty: false, deleted: false, verifiedEmpty: false,
                selectionVerified: lastSelSnap.verified, inBg: stillBg, focusStolen: !stillBg,
                composerCount: 1, focusedMatch: composerFocusedStrict(),
                obsLen: initialProof.obsLen, obsSha: initialProof.obsSha,
                obsTopLen: initialProof.obsTopLen, obsTopSha: initialProof.obsTopSha,
                obsParaLens: initialProof.obsParaLens,
                obsNumChars: lastSelSnap.numChars, obsSelRange: lastSelSnap.rangeDesc, obsSelLen: lastSelSnap.selectedTextLen
            )
        }

        let winFrame = frameAttr(targetWin)
        let prevPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
        let prevWid = prevPid.flatMap { SkyLightDriver.frontWindowID(of: $0) }
        defer {
            if let pp = prevPid, pp != pid, NSWorkspace.shared.frontmostApplication?.processIdentifier == pp {
                _ = SkyLightDriver.setAppActiveWithoutRaise(pid: pid, windowID: targetWid, active: false)
                if let pw = prevWid { _ = SkyLightDriver.focusWindowWithoutRaise(pid: pp, windowID: pw) }
            }
        }

        // 动作 1 前复核：后台预检失效则连无抬窗聚焦都停手
        guard verifyPreActionSafety(requireFocus: false, requireSelection: false) else {
            return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_focus")
        }
        guard SkyLightDriver.focusWindowWithoutRaise(pid: pid, windowID: targetWid).ok else {
            return abortClaimedBeforeDelete("preflight_skylight_focus_failed")
        }
        usleep(80_000)

        // 候投残文的中央可能恰是空行。优先向已核实的输入框请求 AX 焦点，避免点击更改光标。
        // 仅在全部正文/会话/后台校验仍成立、焦点确实回到了同一文档时，允许走一次既有的定向点击。
        func focusOnContainingDocument() -> Bool {
            var ref: CFTypeRef?
            guard AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &ref) == .success,
                  let ref, stringAttr(ref as! AXUIElement, kAXRoleAttribute) == "AXWebArea" else { return false }
            var cur = parentOf(composer.elem)
            for _ in 0..<48 {
                guard let node = cur else { return false }
                if CFEqual(node, ref as! AXUIElement) { return true }
                cur = parentOf(node)
            }
            return false
        }
        if retry {
            guard verifyPreActionSafety(requireFocus: false, requireSelection: false), untouchedCaret() else {
                return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_selection_changed")
            }
            if !composerFocusedStrict() {
                _ = AXUIElementSetAttributeValue(composer.elem, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                usleep(120_000)
            }
        }

        if !retry || !composerFocusedStrict() {
            // 动作 2 前复核：后台预检失效则连点击都停手
            guard verifyPreActionSafety(requireFocus: false, requireSelection: false) else {
                return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_click")
            }
            if retry && (!untouchedCaret() || !focusOnContainingDocument()) {
                return abortClaimedBeforeDelete("retract_aborted_focus_changed")
            }
            let cx = composer.frame.x + min(120, composer.frame.width * 0.5)
            let cy = composer.frame.y + composer.frame.height * 0.5
            let origin = winFrame.map { CGPoint(x: $0.x, y: $0.y) }
            guard SkyLightDriver.postClickToPid(pid: pid, windowID: targetWid, x: cx, y: cy, windowOrigin: origin) else {
                return abortClaimedBeforeDelete("preflight_skylight_click_failed")
            }

            // 动作 3 前复核：再设 AXFocused
            guard verifyPreActionSafety(requireFocus: false, requireSelection: false) else {
                return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_ax_focus")
            }
            _ = AXUIElementSetAttributeValue(composer.elem, kAXFocusedAttribute as CFString, kCFBooleanTrue)
            usleep(80_000)
        }

        // 动作 4 前复核：严格核验焦点、后台、唯一输入框与原始内容后，建立可核验的精确全选范围
        guard verifyPreActionSafety(requireFocus: true, requireSelection: false) else {
            return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_select")
        }

        if retry {
            guard let r = selectedRangeAttr(composer.elem), r.length == 0,
                  readSelection(r, proof: initialProof) == "", composerFocusedStrict() else {
                return abortClaimedBeforeDelete("retract_aborted_selection_changed")
            }
        }

        // 优先尝试经 AXSelectedTextRange 设置精确范围 [0, numChars]（若支持且安全），随后按需发定向 Cmd+A；
        // 无论哪种方式，最终均须通过 verifyFullSelection 实测核验实际选区内容与范围，绝不凭“发过选择事件”放行删除！
        var rangeSettable: DarwinBoolean = false
        if AXUIElementIsAttributeSettable(composer.elem, "AXSelectedTextRange" as CFString, &rangeSettable) == .success,
           rangeSettable.boolValue,
           let nc = intAttr(composer.elem, "AXNumberOfCharacters"),
           nc > 0,
           let topRawStr = initialProof.topRaw,
           let mergedRawStr = initialProof.mergedRaw,
           (nc == topRawStr.utf16.count || nc == mergedRawStr.utf16.count) {
            guard verifyPreActionSafety(requireFocus: true, requireSelection: false) else {
                return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_select")
            }
            var fullRange = CFRange(location: 0, length: nc)
            if let axRangeVal = AXValueCreate(.cfRange, &fullRange) {
                _ = AXUIElementSetAttributeValue(composer.elem, "AXSelectedTextRange" as CFString, axRangeVal)
                usleep(25_000)
            }
        }

        var selectionReady = verifyPreActionSafety(requireFocus: true, requireSelection: true)
        if !selectionReady {
            if retry {
                guard blockedDetail?.hasPrefix("retract_aborted_selection_unverified:") == true,
                      lastSelSnap.selectedTextLen == 0, selectedRangeAttr(composer.elem)?.length == 0 else {
                    return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_select")
                }
            }
            // 若上面因选区未成立（而非后台/焦点/内容变化）未就绪，才发一次定向 Cmd+A 再轮询核验真实选区
            guard verifyPreActionSafety(requireFocus: true, requireSelection: false) else {
                return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_before_select")
            }
            let selectedSent = SkyLightDriver.postKeyToPid(pid: pid, keyCode: 0, flags: .maskCommand) {
                verifyPreActionSafety(requireFocus: true, requireSelection: false)
            }
            guard selectedSent else {
                return abortClaimedBeforeDelete(blockedDetail ?? "retract_select_aborted")
            }
            for _ in 0..<6 {
                usleep(25_000)
                if verifyPreActionSafety(requireFocus: true, requireSelection: true) {
                    selectionReady = true
                    break
                }
                // 如果是非选区原因（如用户抢前台、改正文、失焦、出现附件），立即停止等待
                if let det = blockedDetail, !det.hasPrefix("retract_aborted_selection_unverified:") {
                    return abortClaimedBeforeDelete(det)
                }
            }
        }

        guard selectionReady else {
            return abortClaimedBeforeDelete(blockedDetail ?? "retract_aborted_selection_unverified:not_confirmed")
        }

        // 动作 5（删除）：投递 Backspace 前一瞬间在 beforePost 内将选区、正文、无附件、窗口归属、前后台和焦点全部一起复核！
        let deleted = SkyLightDriver.postKeyToPid(pid: pid, keyCode: 51, flags: []) {
            verifyPreActionSafety(requireFocus: true, requireSelection: true)
        }
        guard deleted else {
            return abortClaimedBeforeDelete(blockedDetail ?? "retract_delete_aborted")
        }

        var verifiedEmpty = false
        for _ in 0..<6 {
            usleep(80_000)
            let snapAfter = readComposerSnapshot(composer.elem, normalizeLineEndings: false)
            if case .resolved(let s) = snapAfter.merge, s.isEmpty, hasInitialTextDraft(composer.elem) == false {
                verifiedEmpty = true
                break
            }
        }
        let stillBg = isTargetProvenInBackground(pid: pid)
        let finalState = verifiedEmpty ? "retracted_verified_empty" : "retract_unknown_or_not_empty"
        let finalDetail = verifiedEmpty ? "exact_residue_retracted_verified_empty" : "retract_post_check_not_empty_or_unknown"
        updateRetractClaimAtomically(path: claimPath, payload: [
            "version": 2,
            "state": finalState,
            "priorFocusAbortSHA256": reauthorizedFocusAbort ?? "",
            "reauthorizedStartCaret": reauthorizedStartCaret,
            "receiptId": cleanReceipt,
            "conversationId": cleanConv,
            "messageId": cleanMsg,
            "claimToken": cleanToken,
            "detail": finalDetail,
            "app": appName,
            "pid": Int(pid),
            "session": cleanSess,
            "expectedFullSha256": normExpFullSha,
            "expectedSha256": normExpSha,
            "expectedTextLen": expectedTextLen,
            "expectedTopSha256": normExpTopSha,
            "expectedParagraphLengths": expectedParagraphLengths,
            "deleted": true,
            "verifiedEmpty": verifiedEmpty,
            "selectionVerified": true,
            "targetInBackground": stillBg,
            "focusStolen": !stillBg,
            "finishedAt": Int(Date().timeIntervalSince1970),
        ])
        return makeResult(
            ok: verifiedEmpty,
            state: finalState,
            detail: finalDetail,
            alreadyEmpty: false,
            deleted: true,
            verifiedEmpty: verifiedEmpty,
            selectionVerified: true,
            inBg: stillBg,
            focusStolen: !stillBg,
            composerCount: 1,
            focusedMatch: true,
            obsLen: initialProof.obsLen,
            obsSha: initialProof.obsSha,
            obsTopLen: initialProof.obsTopLen,
            obsTopSha: initialProof.obsTopSha,
            obsParaLens: initialProof.obsParaLens,
            obsNumChars: lastSelSnap.numChars,
            obsSelRange: lastSelSnap.rangeDesc,
            obsSelLen: lastSelSnap.selectedTextLen
        )
    }

    private static func childrenOf(_ elem: AXUIElement) -> [AXUIElement] {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, kAXChildrenAttribute as CFString, &ref) == .success,
              let list = ref as? [AXUIElement] else {
            return []
        }
        return list
    }
}
