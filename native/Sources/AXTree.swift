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

    /// 唤醒 Electron / Chromium 应用（ZCode、Antigravity、Cursor、VS Code 等）的原生 AX DOM 树
    static func ensureElectronAccessibility(appElem: AXUIElement) {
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
            matchedWindows = windows.filter {
                (stringAttr($0, kAXTitleAttribute) ?? "").localizedCaseInsensitiveContains(filter)
            }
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
            targetWindows = windows.filter { (stringAttr($0, kAXTitleAttribute) ?? "").localizedCaseInsensitiveContains(filter) }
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
                let val = (stringAttr(elem, kAXValueAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let isFocused = boolAttr(elem, kAXFocusedAttribute) ?? false
                if !val.isEmpty {
                    nonEmpty.append(InputSummaryDTO(
                        role: role,
                        title: stringAttr(elem, kAXTitleAttribute),
                        placeholder: stringAttr(elem, "AXPlaceholderValue"),
                        length: val.count,
                        preview: truncate(val, limit: 80),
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

    /// 后台选择单窗口多会话应用（如 ZCode）侧边栏中的目标会话，不激活窗口
    @discardableResult
    static func selectSidebarSessionInBackground(win: AXUIElement, sessionTitle: String, allowClickFallback: Bool = false) -> Bool {
        let wanted = sessionTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !wanted.isEmpty else { return false }
        let winFrame = frameAttr(win)
        let sidebarMaxX = (winFrame?.x ?? 0) + 380.0
        var matchedElem: AXUIElement?
        var matchedFrame: RectDTO?
        var visited = 0

        func walk(_ elem: AXUIElement, depth: Int) {
            guard matchedElem == nil, depth <= 48, visited < 20000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            if role != "AXWindow" && role != "AXWebArea" {
                let title = stringAttr(elem, kAXTitleAttribute) ?? ""
                let val = stringAttr(elem, kAXValueAttribute) ?? ""
                let desc = stringAttr(elem, kAXDescriptionAttribute) ?? ""
                let hitText = [title, val, desc].contains { !$0.isEmpty && $0.localizedCaseInsensitiveContains(wanted) }
                if hitText, let f = frameAttr(elem),
                   f.x <= sidebarMaxX,
                   f.width >= 20, f.width <= 420,
                   f.height >= 10, f.height <= 90 {
                    matchedElem = elem
                    matchedFrame = f
                    return
                }
            }
            for child in childrenOf(elem) {
                walk(child, depth: depth + 1)
            }
        }

        walk(win, depth: 0)
        guard let elem = matchedElem else { return false }
        // 尝试对命中元素或其最近的可点击父节点执行 AXPress
        var pressed = false
        var cur: AXUIElement? = elem
        for _ in 0..<4 {
            guard let node = cur else { break }
            if AXUIElementPerformAction(node, kAXPressAction as CFString) == .success {
                usleep(280_000)
                pressed = true
                break
            }
            var parentRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(node, kAXParentAttribute as CFString, &parentRef) == .success, let p = parentRef {
                cur = (p as! AXUIElement)
            } else {
                break
            }
        }

        // 前台显式跳转模式（jump-session）：部分 Electron/React 侧边栏（如 Antigravity）对 AXPress 返回成功但不触发路由切换，
        // 若窗口标题仍未切到目标会话，则补一次命中行中心的真实点击
        if allowClickFallback, let f = matchedFrame {
            let curTitle = stringAttr(win, kAXTitleAttribute) ?? ""
            if !pressed || !curTitle.localizedCaseInsensitiveContains(wanted) {
                let cx = Double(f.x) + Double(f.width) / 2.0
                let cy = Double(f.y) + Double(f.height) / 2.0
                _ = DesktopActor.click(x: cx, y: cy, right: false, doubleClick: false)
                usleep(250_000)
                return true
            }
        }
        return pressed
    }

    /// 智能后台发送（默认严格零抢焦点；若 React/Chromium 拒绝无焦点键盘事件且 allowFlash=true，则自动等空闲闪切 ~0.25s 发送并立即还原用户原前台窗口）：
    static func backgroundSend(
        appName: String,
        pid: Int32,
        windowTitle: String?,
        sessionTitle: String? = nil,
        text: String,
        dryRun: Bool = false,
        allowFlash: Bool = false
    ) -> ActionResultDTO {
        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)

        var windowsRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
              let windows = windowsRef as? [AXUIElement], !windows.isEmpty else {
            return ActionResultDTO(ok: false, action: "bg-send", detail: "no_ax_windows", app: appName, pid: pid, path: nil)
        }

        let targetWin: AXUIElement
        if let filter = windowTitle, !filter.isEmpty {
            guard let matched = windows.first(where: { (stringAttr($0, kAXTitleAttribute) ?? "").localizedCaseInsensitiveContains(filter) }) else {
                return ActionResultDTO(ok: false, action: "bg-send", detail: "window_title_not_matched", app: appName, pid: pid, path: nil)
            }
            targetWin = matched
        } else {
            targetWin = windows[0]
        }

        // 若指定了侧边栏会话标题（如 ZCode / AGY），先核验窗口标题或后台精准切到该会话；切不到则安全中止，绝不误投到其他对话
        if let sess = sessionTitle, !sess.isEmpty {
            let winTitle = stringAttr(targetWin, kAXTitleAttribute) ?? ""
            if !winTitle.localizedCaseInsensitiveContains(sess) {
                if !selectSidebarSessionInBackground(win: targetWin, sessionTitle: sess) {
                    return ActionResultDTO(ok: false, action: "bg-send", detail: "session_not_matched", app: appName, pid: pid, path: nil)
                }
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

        func collect(_ elem: AXUIElement, depth: Int) {
            guard depth <= 50, visited < 25000 else { return }
            visited += 1
            let role = stringAttr(elem, kAXRoleAttribute) ?? ""
            let enabled = boolAttr(elem, kAXEnabledAttribute) ?? true

            if isEditableTextInput(elem, role: role), enabled, let f = frameAttr(elem), f.width >= 100, f.height >= 16 {
                let roleBonus = (role == "AXTextArea") ? 2000.0 : 500.0
                let posBonus = f.y * 2.0
                let widthBonus = f.width
                let ph = ((stringAttr(elem, "AXPlaceholderValue") ?? "") + " " + (stringAttr(elem, kAXDescriptionAttribute) ?? "")).lowercased()
                let searchPenalty = (ph.contains("search") || ph.contains("搜索") || ph.contains("filter")) ? -3500.0 : 0.0
                let score = roleBonus + posBonus + widthBonus + searchPenalty
                inputs.append(InputCandidate(elem: elem, role: role, frame: f, score: score))
            } else if role == "AXButton", let f = frameAttr(elem), f.width >= 14, f.height >= 14 {
                buttons.append(ButtonCandidate(
                    elem: elem,
                    title: stringAttr(elem, kAXTitleAttribute) ?? "",
                    desc: stringAttr(elem, kAXDescriptionAttribute) ?? "",
                    frame: f,
                    enabled: enabled
                ))
            }

            for child in childrenOf(elem).reversed() {
                collect(child, depth: depth + 1)
            }
        }

        collect(targetWin, depth: 0)

        guard let composer = inputs.max(by: { $0.score < $1.score }) else {
            return ActionResultDTO(ok: false, action: "bg-send", detail: "no_composer_found", app: appName, pid: pid, path: nil)
        }

        let existing = (stringAttr(composer.elem, kAXValueAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if !existing.isEmpty {
            return ActionResultDTO(ok: false, action: "bg-send", detail: "draft_not_empty", app: appName, pid: pid, path: nil)
        }

        if dryRun {
            return ActionResultDTO(
                ok: true,
                action: "bg-send",
                detail: "dry_run_ready:composer=\(composer.role)@\(Int(composer.frame.x)),\(Int(composer.frame.y))(\(Int(composer.frame.width))x\(Int(composer.frame.height))) buttons=\(buttons.count)",
                app: appName,
                pid: pid,
                path: nil
            )
        }

        // Tier 1: 纯后台尝试（先 AXFocused 聚焦 DOM 元素 + AXValue / postToPid Unicode 写入 + 核验是否写入成功）
        _ = AXUIElementSetAttributeValue(composer.elem, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        usleep(60_000)
        _ = AXUIElementSetAttributeValue(composer.elem, kAXValueAttribute as CFString, text as CFString)
        usleep(120_000)

        var currentVal = (stringAttr(composer.elem, kAXValueAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if currentVal.isEmpty {
            // 若 React 忽略 AXValue，再尝试进程定向 Unicode 键入（仍不激活窗口）
            _ = DesktopActor.typeUnicodeToPid(text, pid: pid)
            usleep(120_000)
            currentVal = (stringAttr(composer.elem, kAXValueAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        }

        if !currentVal.isEmpty {
            // 文本已在后台真实进入输入框！寻找被激活的发送按钮并后台 AXPress，否则 postToPid Return
            buttons.removeAll()
            visited = 0
            func collectButtons(_ elem: AXUIElement, depth: Int) {
                guard depth <= 50, visited < 25000 else { return }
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

            let compRect = composer.frame
            let sendKeywords = ["send", "submit", "发送", "提交", "提问"]
            let nearbyButtons = buttons.filter { b in
                b.enabled
                    && b.frame.y >= compRect.y - 24
                    && b.frame.y <= min(winBottomY, compRect.y + compRect.height + 90)
                    && b.frame.x >= compRect.x - 20
                    && b.frame.x <= compRect.x + compRect.width + 120
            }
            let bestSend = nearbyButtons.max { a, b in
                func btnScore(_ c: ButtonCandidate) -> Double {
                    let label = (c.title + " " + c.desc).lowercased()
                    let kw = sendKeywords.contains(where: { label.contains($0) }) ? 5000.0 : 0.0
                    return kw + c.frame.x * 2.0 + c.frame.y
                }
                return btnScore(a) < btnScore(b)
            }

            if let sendBtn = bestSend, AXUIElementPerformAction(sendBtn.elem, kAXPressAction as CFString) == .success {
                usleep(220_000)
                let afterSend = (stringAttr(composer.elem, kAXValueAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                if afterSend.isEmpty {
                    return ActionResultDTO(ok: true, action: "bg-send", detail: "ax_press_zero_focus_verified", app: appName, pid: pid, path: nil)
                }
            }

            _ = DesktopActor.sendKeyToPid("return", pid: pid)
            usleep(220_000)
            let afterRet = (stringAttr(composer.elem, kAXValueAttribute) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if afterRet.isEmpty {
                return ActionResultDTO(ok: true, action: "bg-send", detail: "post_to_pid_zero_focus_verified", app: appName, pid: pid, path: nil)
            }
        }

        // Tier 2: Chromium/React 明确拒绝后台非激活输入时，若允许微闪发送（allowFlash=true），
        // 保存当前前台 App → 精准点击 AX 输入框粘贴并发送 → 立刻还原用户原前台 App（总计 ~0.35s）
        guard allowFlash else {
            return ActionResultDTO(ok: false, action: "bg-send", detail: "react_requires_active_window", app: appName, pid: pid, path: nil)
        }

        let prevApp = NSWorkspace.shared.frontmostApplication
        let focusRes = DesktopActor.focus(appName: appName, pid: pid, titleContains: windowTitle)
        guard focusRes.ok else {
            return ActionResultDTO(ok: false, action: "bg-send", detail: "flash_focus_failed", app: appName, pid: pid, path: nil)
        }
        if let sess = sessionTitle, !sess.isEmpty {
            _ = selectSidebarSessionInBackground(win: targetWin, sessionTitle: sess)
        }
        let cx = composer.frame.x + min(120, composer.frame.width * 0.5)
        let cy = composer.frame.y + composer.frame.height * 0.5
        _ = DesktopActor.click(x: cx, y: cy, right: false, doubleClick: false)
        usleep(80_000)
        // 若后台阶段写入了残留文本先全选覆盖，防止重复粘贴
        _ = DesktopActor.sendKey("cmd+a")
        usleep(30_000)
        let pasteRes = DesktopActor.pasteText(text, preserveClipboard: true)
        usleep(120_000)
        let sendRes = DesktopActor.sendKey("return")
        usleep(140_000)

        // 立刻将焦点还给用户原来的前台窗口！
        if let prev = prevApp, prev.processIdentifier != pid {
            _ = prev.activate(options: [.activateIgnoringOtherApps])
        }

        let ok = pasteRes.ok && sendRes.ok
        return ActionResultDTO(
            ok: ok,
            action: "bg-send",
            detail: ok ? "gentle_flash_sent_and_restored" : "flash_send_failed",
            app: appName,
            pid: pid,
            path: nil
        )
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

        // 先仅按应用名激活主窗口（绝不因当前激活的是其他会话而提前返回 window_title_not_matched，否则永远走不到下方侧边栏切换）
        let focusRes = DesktopActor.focus(appName: appName, pid: nil, titleContains: nil)
        guard focusRes.ok, let pid = focusRes.pid else { return focusRes }
        guard let wanted = sessionTitle?.trimmingCharacters(in: .whitespacesAndNewlines), !wanted.isEmpty else {
            return focusRes
        }

        let appElem = AXUIElementCreateApplication(pid)
        ensureElectronAccessibility(appElem: appElem)

        var windowsRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXWindowsAttribute as CFString, &windowsRef) == .success,
              let windows = windowsRef as? [AXUIElement], let win = windows.first else {
            return focusRes
        }

        // 若窗口标题本身已命中多窗口之一（如 Antigravity），直接返回
        for w in windows {
            if let wt = stringAttr(w, kAXTitleAttribute), wt.localizedCaseInsensitiveContains(wanted) {
                AXUIElementPerformAction(w, kAXRaiseAction as CFString)
                return ActionResultDTO(ok: true, action: "jump-session", detail: "raised_matching_window", app: appName, pid: pid, path: nil)
            }
        }

        // 单窗口多会话应用（如 Antigravity / ZCode / Codex）：在左侧边栏匹配会话标题并触发点击切换
        if selectSidebarSessionInBackground(win: win, sessionTitle: wanted, allowClickFallback: true) {
            return ActionResultDTO(ok: true, action: "jump-session", detail: "ax_pressed_sidebar_session", app: appName, pid: pid, path: nil)
        }

        return ActionResultDTO(ok: true, action: "jump-session", detail: "focused_app_only", app: appName, pid: pid, path: nil)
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
                return settable.boolValue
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

    private static func childrenOf(_ elem: AXUIElement) -> [AXUIElement] {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(elem, kAXChildrenAttribute as CFString, &ref) == .success,
              let list = ref as? [AXUIElement] else {
            return []
        }
        return list
    }
}
