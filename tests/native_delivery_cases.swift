// 只由 run_native_decision_tests.py 组装。每个场景有独立编辑器，记录器只接到实际发出的事件。
// R7 安全契约：共享可变 GUI 输入框无法将读取与 Return/AXPress 原子化：
// 1) noSubmit=false 的所有实际提交（含原 7 例末次读后并发变异 late_*）均须在写入前安全退避，零写入、零提交、零错文、零残留；
// 2) noSubmit=true 的只写预检（AX / PID / SkyLight）保留完整分块、回读核验与防覆盖清理保护。
private func checkSharedSubmitBlocked(
    _ name: String,
    _ route: InputRoute,
    expectedDetail: String = "preflight_shared_editor_non_atomic_submit",
    text: String = "R4 立即执行 tmp/synapse-3b1d541/r4.txt。三项一次做完，自己查漏修完再报。只交调研或测试全绿不予验收。",
    allowFlash: Bool = false,
    preAttachment: Bool = false,
    preSessionMismatch: Bool = false,
    lateMutation: String = ""
) {
    struct SubmittedEvent {
        let targetWindow: String
        let body: String
        let hadAttachments: Bool
    }
    let app = AXUIElement(role: "AXApplication")
    let initialWinTitle = preSessionMismatch ? "Beta" : "Alpha"
    let win = AXUIElement(role: "AXWindow", title: initialWinTitle)
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let parent = AXUIElement(role: "AXWebArea")
    win.add(parent)
    parent.add(input)
    let sendBtn = AXUIElement(role: "AXButton", title: "Send", frame: RectDTO(x: 920, y: 715, width: 32, height: 32))
    var buffer = ""
    var received = [SubmittedEvent]()
    var exactReads = 0
    var lateAttachmentInjected = false
    var lateSessionSwitched = false
    func recordSubmit() {
        received.append(SubmittedEvent(
            targetWindow: win.title ?? "",
            body: buffer,
            hadAttachments: AXTreeReader.hasComposerAttachments(input)
        ))
        buffer = ""
    }
    sendBtn.onPress = { recordSubmit(); return .success }
    parent.add(sendBtn)
    app.windows = [win]
    SimEnv.reset(app)
    configure(route, input)
    if preAttachment {
        parent.add(AXUIElement(role: "AXImage", desc: "Remove attachment",
                                frame: RectDTO(x: 430, y: 658, width: 70, height: 40)))
    }
    let originalClipboard = SimEnv.pasteboardText
    input.onSetValue = { buffer += $0 }
    SimEnv.onPidChunk = { buffer += $0 }
    SimEnv.onSkylightChunk = { buffer += $0 }
    SimEnv.onPaste = { buffer += $0 }
    SimEnv.onPidReturn = { recordSubmit() }
    SimEnv.onSkylightReturn = { recordSubmit() }
    SimEnv.onFlashReturn = { recordSubmit() }
    // 保留原 7 例末次读后文本变异 + 真实附件挂载 + 真实会话切换并发注入钩子
    // （验证生产代码在写入前即安全退避，绝不触发任何错误提交、附件误发或错会话投递）
    SimEnv.onReadValue = { elem in
        guard elem === input else { return nil }
        if !buffer.isEmpty && buffer.utf8.elementsEqual(text.utf8) {
            exactReads += 1
            if exactReads == 3 && !lateMutation.isEmpty {
                switch lateMutation {
                case "short": buffer = "。"
                case "long": buffer += "EXTRA"
                case "space": buffer += " "
                case "tab": buffer += "\t"
                case "attachment":
                    if !lateAttachmentInjected {
                        parent.add(AXUIElement(role: "AXImage", desc: "Remove attachment",
                                               frame: RectDTO(x: 430, y: 658, width: 70, height: 40)))
                        lateAttachmentInjected = true
                    }
                case "session":
                    if !lateSessionSwitched {
                        win.title = "Beta"
                        lateSessionSwitched = true
                    }
                default: break
                }
            }
        }
        return buffer
    }
    let res = AXTreeReader.backgroundSend(
        appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: text, allowFlash: allowFlash, noSubmit: false, strictAtomic: true
    )
    let attempts = SimEnv.skylightReturnCount + SimEnv.pidReturnCount + SimEnv.flashReturnCount + SimEnv.pressCount
    let writes = SimEnv.axWrites + SimEnv.pidChunkCount + SimEnv.skylightChunkCount + SimEnv.pasteCount
    let stateIntact = (win.title == initialWinTitle)
        && (AXTreeReader.hasComposerAttachments(input) == preAttachment)
        && !lateAttachmentInjected && !lateSessionSwitched && exactReads == 0
    expect(name,
           !res.ok && res.detail == expectedDetail
           && received.isEmpty && attempts == 0 && writes == 0 && buffer.isEmpty
           && SimEnv.axFocusSetCount == 0 && SimEnv.clickCount == 0
           && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0
           && SimEnv.pasteboardText == originalClipboard && stateIntact,
           "detail=\(res.detail ?? "") submitted=\(received.count) writes=\(writes) residual=\(buffer.count) axFocus=\(SimEnv.axFocusSetCount) focus=\(SimEnv.focusCalls) target=\(win.title ?? "")")
}

private func checkWritePreflight(
    _ route: InputRoute, _ scenario: String, _ expectedDetail: String,
    text: String = String(repeating: "Ab01", count: 16) + "!",
    cleanedOk: Bool = false, residue: Int? = nil
) {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let parent = AXUIElement(role: "AXWebArea")
    win.add(parent)
    parent.add(input)
    app.windows = [win]
    SimEnv.reset(app)
    configure(route, input)
    var buffer = ""
    var verifiedText = ""
    var exactReads = 0
    var emptyReads = 0
    var injected = false
    var reads = [Int]()
    let originalClipboard = SimEnv.pasteboardText

    func addAttachment() {
        parent.add(AXUIElement(role: "AXImage", desc: "Remove attachment",
                                frame: RectDTO(x: 430, y: 658, width: 70, height: 40)))
        injected = true
    }
    func append(_ value: String) {
        buffer += value
        if scenario == "ax_nil_to_empty" || scenario == "nil_to_exact" {
            if buffer == text { input.valueUnreadable = true }
        } else if scenario == "mid_session" {
            win.title = "Beta"
            injected = true
        } else if scenario == "mid_attachment" {
            addAttachment()
        } else if scenario == "mid_focus" {
            app.focusedElement = AXUIElement(role: "AXTextArea")
            injected = true
        } else if scenario == "event_creation_failed" {
            SimEnv.pidAvailable = false
            injected = true
        }
    }
    input.onSetValue = append
    SimEnv.onPidChunk = append
    SimEnv.onSkylightChunk = append
    SimEnv.onSkylightShiftReturn = { append("\n") }
    SimEnv.onDelete = { verifiedText = buffer; buffer = "" }

    if scenario == "pre_attachment" { addAttachment() }
    SimEnv.onKeyCreated = { key in
        if key == 0 && scenario == "pre_key_session" { win.title = "Beta"; injected = true }
    }
    SimEnv.onSleep = { delay in
        if SimEnv.unreadableReads == 1 && (delay == 50_000 || delay == 60_000) {
            input.valueUnreadable = false
            injected = true
        }
        if scenario == "pre_session" && input.focused && buffer.isEmpty {
            win.title = "Beta"
            injected = true
        }
        if scenario == "cleanup_edit" && SimEnv.eventLog.contains("pid:select") && !injected {
            buffer += "EXTRA"
            injected = true
        }
    }
    SimEnv.onReadValue = { elem in
        guard elem === input else { return nil }
        guard !buffer.isEmpty else { return "" }
        var visible = buffer
        if scenario == "stale" || scenario == "ax_nil_to_empty" { visible = "" }
        if scenario == "lost" && !reads.isEmpty { visible = "" }
        if scenario == "settle_lost" && reads.count < 2 {
            visible = reads.isEmpty ? String(buffer.prefix(16)) : ""
            injected = true
        }
        if visible.isEmpty { emptyReads += 1 }
        if visible.utf8.elementsEqual(text.utf8) {
            exactReads += 1
            if exactReads == 2 {
                switch scenario {
                case "second_read_1": buffer = "!"; injected = true
                case "second_read_70": buffer += "EXTRA"; injected = true
                case "second_read_space": buffer += " "; injected = true
                case "second_read_tab": buffer += "\t"; injected = true
                case "second_read_nfc": buffer = buffer.precomposedStringWithCanonicalMapping; injected = true
                default: break
                }
            }
        }
        reads.append(visible.utf8.count)
        return visible
    }

    let res = AXTreeReader.backgroundSend(
        appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: text,
        allowFlash: false, noSubmit: true
    )
    let noWrite = scenario.hasPrefix("pre_")
    let count = SkyLightDriver.splitSafeUTF16Chunks(text, maxUTF16Units: 16).count
    let expectedChunks = noWrite ? 0 : (scenario.hasPrefix("mid_") || scenario == "event_creation_failed" ? 1 :
                                          (scenario == "lost" ? 2 : count))
    let attempts = SimEnv.skylightReturnCount + SimEnv.pidReturnCount + SimEnv.flashReturnCount + SimEnv.pressCount
    let routeOnly = SimEnv.axWrites == (route == .ax && !noWrite ? 1 : 0)
        && SimEnv.pidChunkCount == (route == .pid ? expectedChunks : 0)
        && SimEnv.skylightChunkCount == (route == .sky ? expectedChunks : 0)
        && SimEnv.pasteCount == 0 && SimEnv.skylightPasteCount == 0
        && SimEnv.pasteboardText == originalClipboard
        && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0
    let detailMatch = cleanedOk ? (res.ok && (res.detail ?? "").hasPrefix(expectedDetail)) : (!res.ok && res.detail == expectedDetail)
    let verifiedOk = !cleanedOk || verifiedText.utf8.elementsEqual(text.utf8)
    expect("\(route)_\(scenario)_\(text.utf16.count)",
           detailMatch && routeOnly && verifiedOk && attempts == 0
           && buffer.count == (residue ?? (cleanedOk ? 0 : text.count)),
           "ok=\(res.ok) detail=\(res.detail ?? "") reads=\(reads) remaining=\(buffer.count) events=\(SimEnv.eventLog)")
}

// A. R7 P0 共享输入框实际提交（noSubmit=false）：含原 7 例末次读后并发变异 late_* + 全通道退避，全部零写入、零提交、零错文、零残留
checkSharedSubmitBlocked("r7_late_sky_1", .sky, lateMutation: "short")
checkSharedSubmitBlocked("r7_late_sky_70", .sky, lateMutation: "long")
checkSharedSubmitBlocked("r7_late_pid_70", .pid, lateMutation: "long")
checkSharedSubmitBlocked("r7_late_ax_70", .ax, lateMutation: "long")
checkSharedSubmitBlocked("r7_late_flash_70", .flash, allowFlash: true, lateMutation: "long")
checkSharedSubmitBlocked("r7_late_space", .sky, lateMutation: "space")
checkSharedSubmitBlocked("r7_late_tab", .sky, lateMutation: "tab")
checkSharedSubmitBlocked("r7_shared_submit_ax", .ax)
checkSharedSubmitBlocked("r7_shared_submit_pid", .pid)
checkSharedSubmitBlocked("r7_shared_submit_sky", .sky)
checkSharedSubmitBlocked("r7_shared_submit_flash", .flash, allowFlash: true)
checkSharedSubmitBlocked("r7_preflight_no_flash", .flash, expectedDetail: "preflight_react_requires_active_window", allowFlash: false)
checkSharedSubmitBlocked("r7_preflight_attachment", .ax, expectedDetail: "preflight_draft_has_attachments", preAttachment: true)
checkSharedSubmitBlocked("r7_preflight_wrong_session", .ax, expectedDetail: "window_title_not_matched", preSessionMismatch: true)
checkSharedSubmitBlocked("r7_late_attachment_sky", .sky, lateMutation: "attachment")
checkSharedSubmitBlocked("r7_late_attachment_flash", .flash, allowFlash: true, lateMutation: "attachment")
checkSharedSubmitBlocked("r7_late_session_sky", .sky, lateMutation: "session")
checkSharedSubmitBlocked("r7_late_session_pid", .pid, lateMutation: "session")
checkSharedSubmitBlocked("r7_late_session_flash", .flash, allowFlash: true, lateMutation: "session")

// A2. 只读预检（dryRun=true）在全部四类输入通道保持正常成功且零写入、零提交、零按压、零焦点设置、零剪贴板
for route: InputRoute in [.ax, .pid, .sky, .flash] {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(input); app.windows = [win]
    SimEnv.reset(app)
    configure(route, input)
    let dr = AXTreeReader.backgroundSend(
        appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "dry run check", dryRun: true, allowFlash: false, noSubmit: false
    )
    expect("r7_dry_run_ok_\(route)",
           dr.ok && (dr.detail ?? "").hasPrefix("dry_run_ready")
           && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0 && SimEnv.clickCount == 0
           && SimEnv.axWrites == 0 && SimEnv.pidChunkCount == 0 && SimEnv.skylightChunkCount == 0
           && SimEnv.pasteCount == 0 && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
           "ok=\(dr.ok) detail=\(dr.detail ?? "") press=\(SimEnv.pressCount) axFocus=\(SimEnv.axFocusSetCount)")
}

// A3. noSubmit 清理前键创建瞬间变异（改文 / 失焦 / 真实挂载附件 / 真实切换会话）拦截保护
for route: InputRoute in [.ax, .pid, .sky] {
    for kind in ["edit", "focus", "attachment", "session"] {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "Alpha")
        let parent = AXUIElement(role: "AXWebArea")
        let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
        parent.add(input); win.add(parent); app.windows = [win]
        SimEnv.reset(app)
        configure(route, input)
        let txt = "R7 cleanup key creation guard check text"
        var buf = ""
        input.onSetValue = { buf += $0 }
        SimEnv.onPidChunk = { buf += $0 }
        SimEnv.onSkylightChunk = { buf += $0 }
        SimEnv.onReadValue = { elem in elem === input ? buf : nil }
        var mutated = false
        SimEnv.onKeyCreated = { key in
            if key == 0 && buf == txt && !mutated {
                mutated = true
                if kind == "edit" { buf += "EXTRA" }
                if kind == "focus" { input.focused = false }
                if kind == "attachment" {
                    parent.add(AXUIElement(role: "AXImage", desc: "Remove attachment",
                                           frame: RectDTO(x: 430, y: 658, width: 70, height: 40)))
                }
                if kind == "session" { win.title = "Beta" }
            }
        }
        let res = AXTreeReader.backgroundSend(
            appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
            text: txt, allowFlash: false, noSubmit: true
        )
        let expected: String
        switch kind {
        case "edit": expected = "cleanup_aborted_content_changed"
        case "focus": expected = "write_unverified_focus_changed"
        case "attachment": expected = "write_unverified_attachments_changed"
        default: expected = "write_unverified_session_changed"
        }
        let expectedBuf = kind == "edit" ? (txt + "EXTRA") : txt
        let expectedTarget = kind == "session" ? "Beta" : "Alpha"
        let expectedAttach = kind == "attachment"
        expect("r7_nosubmit_key_creation_\(kind)_\(route)",
               !res.ok && res.detail == expected && mutated
               && buf == expectedBuf && win.title == expectedTarget
               && AXTreeReader.hasComposerAttachments(input) == expectedAttach
               && SimEnv.pidDeleteCount == 0 && SimEnv.skylightReturnCount == 0
               && SimEnv.pidReturnCount == 0 && SimEnv.pressCount == 0 && SimEnv.focusCalls == 0,
               "detail=\(res.detail ?? "") mutated=\(mutated) del=\(SimEnv.pidDeleteCount) target=\(win.title ?? "") attach=\(AXTreeReader.hasComposerAttachments(input))")
    }
}

// B. 只写预检与清理保护（noSubmit=true）：保留全部 AX / PID / SkyLight 分块、回读、防覆盖、边界与清理断言
checkWritePreflight(.ax, "normal", "tier1_no_submit_verified:", cleanedOk: true)
checkWritePreflight(.pid, "normal", "tier1_no_submit_verified:", cleanedOk: true)
checkWritePreflight(.sky, "normal", "skylight_no_submit_verified:", cleanedOk: true)
checkWritePreflight(.ax, "settle_lost", "write_unverified_state_lost")
checkWritePreflight(.ax, "pre_session", "preflight_session_not_matched", residue: 0)
checkWritePreflight(.ax, "pre_attachment", "preflight_draft_has_attachments", residue: 0)
checkWritePreflight(.ax, "ax_nil_to_empty", "write_unverified_unreadable")
checkWritePreflight(.pid, "nil_to_exact", "write_unverified_unreadable")
checkWritePreflight(.pid, "event_creation_failed", "write_unverified_partial", residue: 16)
checkWritePreflight(.ax, "cleanup_edit", "cleanup_aborted_content_changed", residue: 70)
checkWritePreflight(.ax, "second_read_nfc", "cleanup_aborted_content_changed", text: "e\u{0301}", residue: 1)
for route: InputRoute in [.pid, .sky] {
    checkWritePreflight(route, "pre_key_session", "preflight_session_not_matched", residue: 0)
    checkWritePreflight(route, "lost", "write_unverified_state_lost", residue: 32)
    checkWritePreflight(route, "mid_session", "write_unverified_session_changed", residue: 16)
    checkWritePreflight(route, "mid_attachment", "write_unverified_attachments_changed", residue: 16)
    checkWritePreflight(route, "mid_focus", "write_unverified_focus_changed", residue: 16)
}
for route: InputRoute in [.ax, .pid, .sky] {
    checkWritePreflight(route, "stale", "write_unverified_empty")
    checkWritePreflight(route, "second_read_1", "cleanup_aborted_content_changed", residue: 1)
    checkWritePreflight(route, "second_read_70", "cleanup_aborted_content_changed", residue: 70)
    checkWritePreflight(route, "second_read_space", "cleanup_aborted_content_changed", residue: 66)
    checkWritePreflight(route, "second_read_tab", "cleanup_aborted_content_changed", residue: 66)
}
for length in [16, 17, 64, 65, 80, 81] {
    let sample = String(repeating: "x", count: length - 1) + "!"
    checkWritePreflight(.sky, "boundary", "skylight_no_submit_verified:", text: sample, cleanedOk: true)
    if length <= 80 { checkWritePreflight(.pid, "boundary", "tier1_no_submit_verified:", text: sample, cleanedOk: true) }
}

// C. 共享 GUI 会话定位安全、预检只读、真实侧栏身份核验与主动跳转全矩阵对照
private func makeSendCollisionApp(
    windowTitle: String = "Alpha",
    initialDraft: String = "stale-draft",
    nestedButtonText: Bool = false,
    putButtonInSidebar: Bool = false
) -> (app: AXUIElement, win: AXUIElement, web: AXUIElement, input: AXUIElement, sendBtn: AXUIElement, submitted: () -> [(String, String)]) {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: windowTitle, frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let web = AXUIElement(role: "AXWebArea", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    win.add(web)
    let input = AXUIElement(role: "AXTextArea", value: initialDraft, frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    let sendBtn = AXUIElement(
        role: "AXButton",
        title: nestedButtonText ? "" : "Send",
        desc: nestedButtonText ? "Submit message" : nil,
        value: "",
        frame: RectDTO(x: putButtonInSidebar ? 20 : 330, y: putButtonInSidebar ? 240 : 705, width: 60, height: 30)
    )
    if nestedButtonText {
        let grp = AXUIElement(role: "AXGroup", frame: sendBtn.frame)
        let st = AXUIElement(role: "AXStaticText", value: "Send", frame: sendBtn.frame)
        grp.add(st); sendBtn.add(grp)
    }
    var submits = [(String, String)]()
    sendBtn.onPress = {
        submits.append((win.title ?? "", input.value ?? ""))
        input.value = ""
        return .success
    }
    if putButtonInSidebar {
        let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
        sidebar.add(sendBtn)
        web.add(sidebar)
    } else {
        web.add(sendBtn)
    }
    web.add(input)
    app.windows = [win]
    return (app, win, web, input, sendBtn, { submits })
}

// C1. P0 其二复现：名为 Send 的会话与左侧 Send 按钮重名（含普通 / dry-run / no-submit × 有旧草稿与空输入框）
for (label, draft) in [("with_draft", "stale-draft"), ("empty_input", "")] {
    for (mode, dry, noSub) in [("normal", false, false), ("dry_run", true, false), ("no_submit", false, true)] {
        let env = makeSendCollisionApp(initialDraft: draft)
        SimEnv.reset(env.app)
        configure(.ax, env.input)
        let res = AXTreeReader.backgroundSend(
            appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Send",
            text: "intended", dryRun: dry, allowFlash: false, noSubmit: noSub
        )
        let postDraft = AXTreeReader.checkDrafts(appName: "Editor", pid: 1, windowTitle: "Alpha")
        let draftExpectedEmpty = draft.isEmpty
        expect("r9_send_button_collision_\(label)_\(mode)",
               !res.ok && res.detail == "preflight_session_not_matched"
               && env.submitted().isEmpty && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0
               && SimEnv.axWrites == 0 && SimEnv.focusCalls == 0
               && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0
               && env.input.value == draft && postDraft.allEmpty == draftExpectedEmpty,
               "detail=\(res.detail ?? "") press=\(SimEnv.pressCount) submits=\(env.submitted()) draft=\(env.input.value ?? "")")
    }
}

// C2. 嵌套文本按钮（左侧主区及侧栏内部）与侧栏行内操作按钮（AXRow 内含 AXButton("Send")）绝不误按
for (variant, inSidebar) in [("nested_main_btn", false), ("nested_sidebar_btn", true)] {
    for (mode, dry, noSub) in [("normal", false, false), ("dry_run", true, false), ("no_submit", false, true)] {
        let env = makeSendCollisionApp(initialDraft: "stale-draft", nestedButtonText: true, putButtonInSidebar: inSidebar)
        SimEnv.reset(env.app)
        configure(.ax, env.input)
        let res = AXTreeReader.backgroundSend(
            appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Send",
            text: "intended", dryRun: dry, allowFlash: false, noSubmit: noSub
        )
        expect("r9_\(variant)_\(mode)",
               !res.ok && res.detail == "preflight_session_not_matched"
               && env.submitted().isEmpty && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0
               && env.input.value == "stale-draft" && SimEnv.focusCalls == 0,
               "detail=\(res.detail ?? "") press=\(SimEnv.pressCount) submits=\(env.submitted())")
    }
}

do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    let row = AXUIElement(role: "AXRow", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 36))
    let titleText = AXUIElement(role: "AXStaticText", value: "Alpha", frame: RectDTO(x: 16, y: 126, width: 140, height: 20))
    let innerSendBtn = AXUIElement(role: "AXButton", title: "Send", frame: RectDTO(x: 200, y: 124, width: 40, height: 24))
    let input = AXUIElement(role: "AXTextArea", value: "stale-draft", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    var btnPressed = false
    innerSendBtn.onPress = { btnPressed = true; input.value = ""; return .success }
    row.add(titleText); row.add(innerSendBtn); sidebar.add(row)
    win.add(sidebar); win.add(input); app.windows = [win]
    SimEnv.reset(app)
    let res = AXTreeReader.backgroundSend(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "intended", dryRun: false, allowFlash: false, noSubmit: true
    )
    let jump = AXTreeReader.jumpToRunningAppSession(appName: "ZCode", pid: 1, sessionTitle: "Send")
    expect("r9_row_inner_action_button_ignored",
           !res.ok && res.detail == "preflight_session_not_matched"
           && !jump.ok && jump.detail == "session_not_matched"
           && !btnPressed && SimEnv.pressCount == 0 && SimEnv.focusCalls == 0 && input.value == "stale-draft",
           "res=\(res.detail ?? "") jump=\(jump.detail ?? "") press=\(SimEnv.pressCount)")
}

// C3. 祖先任意 AXPress 禁令：
//   - 原会话不可识别时，写前即安全退避（0 按压、0 爬升）；
//   - 即使原会话唯一可恢复且目标侧栏行 AXPress 失败，绝不沿父链爬升按祖先节点
do {
    let appNoOrig = AXUIElement(role: "AXApplication")
    let winNoOrig = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let anc0 = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sb0 = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    let row0 = AXUIElement(role: "AXRow", title: "Send", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 36))
    let input0 = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    var anc0Pressed = false
    var row0Pressed = 0
    anc0.onPress = { anc0Pressed = true; return .success }
    sb0.onPress = { anc0Pressed = true; return .success }
    row0.onPress = { row0Pressed += 1; return .failure }
    sb0.add(row0); anc0.add(sb0); anc0.add(input0); winNoOrig.add(anc0); appNoOrig.windows = [winNoOrig]
    SimEnv.reset(appNoOrig)
    let bgNoOrig = AXTreeReader.backgroundSend(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "hi", dryRun: false, allowFlash: false, noSubmit: true
    )
    expect("r9_unrestorable_original_blocks_before_any_press",
           !bgNoOrig.ok && bgNoOrig.detail == "preflight_session_not_matched"
           && !anc0Pressed && row0Pressed == 0 && SimEnv.pressCount == 0 && SimEnv.axWrites == 0,
           "detail=\(bgNoOrig.detail ?? "") anc=\(anc0Pressed) row=\(row0Pressed) press=\(SimEnv.pressCount)")

    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let ancestor = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    let rowAlpha = AXUIElement(role: "AXRow", title: "Alpha", value: "", frame: RectDTO(x: 8, y: 80, width: 240, height: 36))
    rowAlpha.selected = true
    let row = AXUIElement(role: "AXRow", title: "Send", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 36))
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    var ancestorPressed = false
    var rowPressed = 0
    ancestor.onPress = { ancestorPressed = true; return .success }
    sidebar.onPress = { ancestorPressed = true; return .success }
    row.onPress = { rowPressed += 1; return .failure }
    sidebar.add(rowAlpha); sidebar.add(row); ancestor.add(sidebar); ancestor.add(input); win.add(ancestor); app.windows = [win]
    SimEnv.reset(app)
    let bg = AXTreeReader.backgroundSend(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "hi", dryRun: false, allowFlash: false, noSubmit: true
    )
    expect("r9_never_climbs_ancestor_for_axpress",
           !bg.ok && bg.detail == "preflight_session_not_matched"
           && !ancestorPressed && rowPressed == 1 && SimEnv.pressCount == 1 && rowAlpha.selected && SimEnv.axWrites == 0,
           "detail=\(bg.detail ?? "") ancestorPressed=\(ancestorPressed) rowPressed=\(rowPressed) totalPress=\(SimEnv.pressCount)")
}

// C4. 相似标题拒绝（禁止包含匹配）：窗口标题和侧栏标题均不匹配 "Send feedback" / "Resend" / "Send 2" / 拆字嵌套 / 行title与子文本冲突
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Send feedback - Editor", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    let r1 = AXUIElement(role: "AXRow", title: "Send feedback", value: "", frame: RectDTO(x: 8, y: 100, width: 240, height: 32))
    let r2 = AXUIElement(role: "AXRow", title: "Resend", value: "", frame: RectDTO(x: 8, y: 140, width: 240, height: 32))
    let r3 = AXUIElement(role: "AXRow", title: "Send 2", value: "", frame: RectDTO(x: 8, y: 180, width: 240, height: 32))
    let r4 = AXUIElement(role: "AXRow", title: "", value: "", frame: RectDTO(x: 8, y: 220, width: 240, height: 32))
    r4.add(AXUIElement(role: "AXStaticText", value: "Send", frame: RectDTO(x: 12, y: 224, width: 50, height: 20)))
    r4.add(AXUIElement(role: "AXStaticText", value: "feedback", frame: RectDTO(x: 66, y: 224, width: 80, height: 20)))
    let r5 = AXUIElement(role: "AXRow", title: "Send message", value: "", frame: RectDTO(x: 8, y: 260, width: 240, height: 32))
    r5.add(AXUIElement(role: "AXStaticText", value: "Send", frame: RectDTO(x: 12, y: 264, width: 50, height: 20)))
    for r in [r1, r2, r3, r4, r5] { sidebar.add(r) }
    let input = AXUIElement(role: "AXTextArea", value: "stale-draft", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(sidebar); win.add(input); app.windows = [win]

    for (mode, dry, noSub) in [("normal", false, false), ("dry_run", true, false), ("no_submit", false, true)] {
        SimEnv.reset(app)
        let res = AXTreeReader.backgroundSend(
            appName: "Editor", pid: 1, windowTitle: "Editor", sessionTitle: "Send",
            text: "intended", dryRun: dry, allowFlash: false, noSubmit: noSub
        )
        expect("r9_similar_titles_rejected_\(mode)",
               !res.ok && res.detail == "preflight_session_not_matched"
               && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0 && SimEnv.focusCalls == 0
               && input.value == "stale-draft",
               "detail=\(res.detail ?? "") press=\(SimEnv.pressCount)")
    }
    SimEnv.reset(app)
    let jump = AXTreeReader.jumpToRunningAppSession(appName: "Editor", pid: 1, sessionTitle: "Send")
    expect("r9_similar_titles_rejected_jump",
           !jump.ok && jump.detail == "session_not_matched"
           && SimEnv.pressCount == 0 && SimEnv.clickCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(jump.detail ?? "") focus=\(SimEnv.focusCalls) press=\(SimEnv.pressCount)")
}

// C5. 同名歧义拒绝（两条同名真实侧栏会话行：均未选中 / 其一已选中）
for oneSelected in [false, true] {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    let r1 = AXUIElement(role: "AXRow", title: "Send", value: "", frame: RectDTO(x: 8, y: 100, width: 240, height: 32))
    let r2 = AXUIElement(role: "AXRow", title: "Send", value: "", frame: RectDTO(x: 8, y: 140, width: 240, height: 32))
    r1.selected = oneSelected
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    sidebar.add(r1); sidebar.add(r2); win.add(sidebar); win.add(input); app.windows = [win]

    let tag = oneSelected ? "one_selected" : "none_selected"
    for (mode, dry, noSub) in [("normal", false, false), ("dry_run", true, false), ("no_submit", false, true)] {
        SimEnv.reset(app)
        let res = AXTreeReader.backgroundSend(
            appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
            text: "intended", dryRun: dry, allowFlash: false, noSubmit: noSub
        )
        expect("r9_duplicate_session_ambiguous_\(tag)_\(mode)",
               !res.ok && res.detail == "preflight_session_not_matched"
               && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0 && SimEnv.axWrites == 0 && SimEnv.focusCalls == 0,
               "detail=\(res.detail ?? "") press=\(SimEnv.pressCount)")
    }
    SimEnv.reset(app)
    let jump = AXTreeReader.jumpToRunningAppSession(appName: "ZCode", pid: 1, sessionTitle: "Send")
    expect("r9_duplicate_session_ambiguous_\(tag)_jump",
           !jump.ok && jump.detail == "ambiguous_session_title"
           && SimEnv.pressCount == 0 && SimEnv.clickCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(jump.detail ?? "") focus=\(SimEnv.focusCalls) press=\(SimEnv.pressCount)")
}

// C6. 伪侧栏容器（全宽主区 AXList 覆盖输入框）与裸 AXLink 拒绝
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let fakeFullList = AXUIElement(role: "AXList", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let fakeRow = AXUIElement(role: "AXRow", title: "Send", value: "", frame: RectDTO(x: 20, y: 120, width: 200, height: 32))
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    fakeFullList.add(fakeRow); fakeFullList.add(input); win.add(fakeFullList); app.windows = [win]
    SimEnv.reset(app)
    let bg = AXTreeReader.backgroundSend(appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Send", text: "hi", noSubmit: true)
    let jump = AXTreeReader.jumpToRunningAppSession(appName: "Editor", pid: 1, sessionTitle: "Send")
    expect("r9_full_width_non_sidebar_list_rejected",
           !bg.ok && bg.detail == "preflight_session_not_matched"
           && !jump.ok && jump.detail == "session_not_matched"
           && SimEnv.pressCount == 0 && SimEnv.focusCalls == 0,
           "bg=\(bg.detail ?? "") jump=\(jump.detail ?? "") press=\(SimEnv.pressCount)")
}

// C7. 存在唯一合法未选中真实侧栏行 "Send" 且原会话 "Alpha" 唯一可恢复时：
//   - dry-run 全程只读（零 AXPress）
//   - 普通 bg-send 明确将拒绝的提交在任何交互之前拦截（零 AXPress、零 AXFocused）
//   - no-submit 在当前旧会话含草稿时不切走；在后台空框时仅按真实侧栏行（不按同名 Send 按钮）、完成安全只写核验并自动恢复原会话 Alpha
//   - 目标在前台时绝不切走（零 AXPress、Alpha 保持选中）
do {
    func buildSwitchableFixture(initialDraft: String) -> (app: AXUIElement, win: AXUIElement, rowOrig: AXUIElement, row: AXUIElement, input: AXUIElement, btnPressed: () -> Int, rowPressed: () -> Int, restorePressed: () -> Int) {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
        let sidebar = AXUIElement(role: "AXOutline", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
        let rowAlpha = AXUIElement(role: "AXRow", title: "Alpha", value: "", frame: RectDTO(x: 8, y: 100, width: 240, height: 32))
        rowAlpha.selected = true
        let rowSend = AXUIElement(role: "AXRow", title: "", value: "", frame: RectDTO(x: 8, y: 140, width: 240, height: 32))
        let cell = AXUIElement(role: "AXCell", title: "", value: "", frame: RectDTO(x: 8, y: 140, width: 240, height: 32))
        cell.add(AXUIElement(role: "AXStaticText", value: "Send", frame: RectDTO(x: 16, y: 146, width: 120, height: 20)))
        rowSend.add(cell)
        sidebar.add(rowAlpha); sidebar.add(rowSend)
        let input = AXUIElement(role: "AXTextArea", value: initialDraft, frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
        let sendBtn = AXUIElement(role: "AXButton", title: "Send", frame: RectDTO(x: 330, y: 705, width: 30, height: 30))
        var btnCount = 0
        var rCount = 0
        var restoreCount = 0
        sendBtn.onPress = { btnCount += 1; input.value = ""; return .success }
        rowSend.onPress = { rCount += 1; rowAlpha.selected = false; rowSend.selected = true; return .success }
        rowAlpha.onPress = { restoreCount += 1; rowSend.selected = false; rowAlpha.selected = true; return .success }
        win.add(sidebar); win.add(sendBtn); win.add(input); app.windows = [win]
        return (app, win, rowAlpha, rowSend, input, { btnCount }, { rCount }, { restoreCount })
    }

    for (mode, dry, noSub) in [("dry_run", true, false), ("normal_blocked_before_interaction", false, false), ("no_submit_with_draft_protected", false, true)] {
        let fx = buildSwitchableFixture(initialDraft: "stale-draft")
        SimEnv.reset(fx.app)
        configure(.ax, fx.input)
        let res = AXTreeReader.backgroundSend(
            appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
            text: "intended", dryRun: dry, allowFlash: false, noSubmit: noSub
        )
        expect("r9_unselected_valid_row_\(mode)",
               !res.ok && res.detail == "preflight_session_not_matched"
               && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0
               && fx.btnPressed() == 0 && fx.rowPressed() == 0 && fx.input.value == "stale-draft",
               "detail=\(res.detail ?? "") press=\(SimEnv.pressCount) btn=\(fx.btnPressed()) row=\(fx.rowPressed())")
    }

    // 后台空框下 no-submit 仅按唯一合法真实侧栏行切换（不按同名 Send 按钮），校验清理后自动恢复原会话 Alpha 并核实恢复
    let fxEmpty = buildSwitchableFixture(initialDraft: "")
    SimEnv.reset(fxEmpty.app)
    configure(.ax, fxEmpty.input)
    var buf = ""
    var verified = ""
    fxEmpty.input.onSetValue = { buf += $0 }
    SimEnv.onReadValue = { elem in elem === fxEmpty.input ? buf : nil }
    SimEnv.onDelete = { verified = buf; buf = "" }
    let resNoSub = AXTreeReader.backgroundSendDetailed(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "safe write verify", dryRun: false, allowFlash: false, noSubmit: true
    )
    expect("r9_no_submit_switches_only_verified_sidebar_row",
           resNoSub.actionResult.ok && (resNoSub.actionResult.detail ?? "").hasPrefix("tier1_no_submit_verified:")
           && fxEmpty.rowPressed() == 1 && fxEmpty.restorePressed() == 1 && fxEmpty.btnPressed() == 0
           && fxEmpty.rowOrig.selected && !fxEmpty.row.selected
           && resNoSub.switchReport.sessionSwitched && resNoSub.switchReport.originalSessionRestored
           && resNoSub.switchReport.restoreVerified && resNoSub.switchReport.originalSessionLabel == "Alpha"
           && verified == "safe write verify" && buf.isEmpty
           && SimEnv.pidReturnCount == 0 && SimEnv.skylightReturnCount == 0 && SimEnv.focusCalls == 0,
           "ok=\(resNoSub.actionResult.ok) detail=\(resNoSub.actionResult.detail ?? "") row=\(fxEmpty.rowPressed()) restore=\(fxEmpty.restorePressed()) report=\(resNoSub.switchReport)")
}

// C8. 已正确选中时的正常对照（泛化窗口 ZCode + 语义导航侧栏 + 唯一已选中嵌套行 Send + 同屏 Send 按钮）
for route: InputRoute in [.ax, .sky] {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    sidebar.subrole = "AXLandmarkNavigation"
    let row = AXUIElement(role: "AXRow", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    row.selected = true
    let cell = AXUIElement(role: "AXCell", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    cell.add(AXUIElement(role: "AXStaticText", value: "Send", frame: RectDTO(x: 16, y: 126, width: 100, height: 20)))
    row.add(cell); sidebar.add(row)
    let sendBtn = AXUIElement(role: "AXButton", title: "Send", frame: RectDTO(x: 330, y: 705, width: 30, height: 30))
    var btnPressed = 0
    sendBtn.onPress = { btnPressed += 1; return .success }
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(sidebar); win.add(sendBtn); win.add(input); app.windows = [win]

    // dry-run 正常通过且零副作用
    SimEnv.reset(app)
    configure(route, input)
    let dr = AXTreeReader.backgroundSend(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "dry run ok", dryRun: true, allowFlash: false, noSubmit: false
    )
    expect("r9_selected_send_session_dry_run_ok_\(route)",
           dr.ok && (dr.detail ?? "").hasPrefix("dry_run_ready:")
           && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0 && btnPressed == 0 && SimEnv.axWrites == 0,
           "ok=\(dr.ok) detail=\(dr.detail ?? "") press=\(SimEnv.pressCount)")

    // no-submit 正常完成只写与清理核验且零按压
    SimEnv.reset(app)
    configure(route, input)
    var buf = ""
    var verified = ""
    input.onSetValue = { buf += $0 }
    SimEnv.onSkylightChunk = { buf += $0 }
    SimEnv.onReadValue = { elem in elem === input ? buf : nil }
    SimEnv.onDelete = { verified = buf; buf = "" }
    let ns = AXTreeReader.backgroundSend(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "verified body", dryRun: false, allowFlash: false, noSubmit: true
    )
    let expectedPrefix = route == .sky ? "skylight_no_submit_verified:" : "tier1_no_submit_verified:"
    expect("r9_selected_send_session_no_submit_ok_\(route)",
           ns.ok && (ns.detail ?? "").hasPrefix(expectedPrefix)
           && verified == "verified body" && buf.isEmpty
           && SimEnv.pressCount == 0 && btnPressed == 0 && SimEnv.focusCalls == 0,
           "ok=\(ns.ok) detail=\(ns.detail ?? "") press=\(SimEnv.pressCount)")

    // strictAtomic 模式写前安全退避且零按压、零 AXFocused、零写入
    SimEnv.reset(app)
    configure(route, input)
    let bg = AXTreeReader.backgroundSend(
        appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "Send",
        text: "blocked submit", dryRun: false, allowFlash: false, noSubmit: false, strictAtomic: true
    )
    expect("r9_selected_send_session_normal_atomic_guard_\(route)",
           !bg.ok && bg.detail == "preflight_shared_editor_non_atomic_submit"
           && SimEnv.pressCount == 0 && SimEnv.axFocusSetCount == 0 && btnPressed == 0
           && SimEnv.axWrites == 0 && SimEnv.skylightChunkCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(bg.detail ?? "") press=\(SimEnv.pressCount) axFocus=\(SimEnv.axFocusSetCount)")
}

// D. R10 恢复可用工作态桌面自动投递：空闲空框正常自动提交 + 并发 HID 输入拦截 + 空闲门槛 + 隐藏窗口 + 非当前侧栏后台切会话
for route: InputRoute in [.ax, .pid, .sky] {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(input); app.windows = [win]
    SimEnv.reset(app)
    configure(route, input)
    var buf = ""
    var submitted = [String]()
    let payload = "R10 自动后台投递测试 🚀"
    input.onSetValue = { buf += $0 }
    SimEnv.onPidChunk = { buf += $0 }
    SimEnv.onSkylightChunk = { buf += $0 }
    SimEnv.onReadValue = { elem in elem === input ? buf : nil }
    SimEnv.onPidReturn = { submitted.append(buf); buf = "" }
    SimEnv.onSkylightReturn = { submitted.append(buf); buf = "" }
    let res = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: payload, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0, strictAtomic: false
    )
    expect("r10_working_bg_autosubmit_\(route)",
           !res.ok && (res.detail ?? "").hasPrefix("submit_unconfirmed_")
           && submitted == [payload] && buf.isEmpty
           && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "") submitted=\(submitted) focus=\(SimEnv.focusCalls)")
}

// D2. R10 仅当目标 App 在前台时写入期间 HID 事件才中止提交；其他前台应用的点击/按键绝不误拦后台目标
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(input); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, input)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(1) // 目标 App 在前台
    var buf = ""
    var submitted = 0
    SimEnv.onSkylightChunk = { chunk in
        buf += chunk
        SimEnv.hidKeyCount += 1
    }
    SimEnv.onReadValue = { elem in elem === input ? buf : nil }
    SimEnv.onSkylightReturn = { submitted += 1 }
    let res = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "R10 目标前台并发键盘输入拦截测试正文", allowFlash: false, noSubmit: false
    )
    expect("r10_hid_user_input_during_write_aborts_submit",
           !res.ok && res.detail == "write_unverified_user_input_detected" && submitted == 0 && SimEnv.focusCalls == 0,
           "ok=\(res.ok) detail=\(res.detail ?? "") submitted=\(submitted)")

    // 对照：用户在其他前台应用（PID 826）持续活跃、点击与按键时，后台目标 App（PID 1）正常完整提交
    SimEnv.reset(app)
    configure(.sky, input)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(826)
    SimEnv.idleSeconds = 0.05
    var bgBuf = ""
    var bgSubmitted = [String]()
    let bgPayload = "其他应用忙且有点击按键时后台目标仍正常提交 🚀"
    SimEnv.onSkylightChunk = { chunk in
        bgBuf += chunk
        SimEnv.hidClickCount += 1
        SimEnv.hidKeyCount += 1
    }
    SimEnv.onReadValue = { elem in elem === input ? bgBuf : nil }
    SimEnv.onSkylightReturn = { bgSubmitted.append(bgBuf); bgBuf = "" }
    let resBg = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: bgPayload, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_other_app_busy_click_key_does_not_block_bg_target",
           !resBg.ok && (resBg.detail ?? "").hasPrefix("submit_unconfirmed_")
           && bgSubmitted == [bgPayload] && bgBuf.isEmpty && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
           "ok=\(resBg.ok) detail=\(resBg.detail ?? "") submitted=\(bgSubmitted)")
}

// D3. R10 目标在前台且空闲不足 -> deferred_busy 零写入；应用隐藏且禁止微闪 -> preflight_window_hidden_no_flash 零写入
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Alpha")
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(input); app.windows = [win]
    SimEnv.reset(app)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(1) // 目标 App 自身在前台活跃
    SimEnv.idleSeconds = 0.4
    let rBusy = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "busy check", allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_preflight_hid_busy_defers_cleanly",
           !rBusy.ok && rBusy.detail == "deferred_busy" && SimEnv.axWrites == 0 && SimEnv.skylightChunkCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(rBusy.detail ?? "")")

    SimEnv.reset(app)
    SimEnv.runningAppHidden = true
    let rHidden = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "hidden check", allowFlash: false, noSubmit: false
    )
    let rHiddenDry = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "hidden dry check", dryRun: true, allowFlash: false, noSubmit: false
    )
    expect("r10_hidden_app_no_flash_defers_cleanly",
           !rHidden.ok && rHidden.detail == "preflight_window_hidden_no_flash"
           && !rHiddenDry.ok && rHiddenDry.detail == "preflight_window_hidden_no_flash"
           && SimEnv.axWrites == 0 && SimEnv.focusCalls == 0,
           "detail=\(rHidden.detail ?? "") dry=\(rHiddenDry.detail ?? "")")

    // 最小化窗口在 --no-flash（allowFlash=false）下 dry-run 与实发均须直接退避，严禁主动取消最小化
    SimEnv.reset(app)
    win.minimized = true
    let rMin = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "minimized check", allowFlash: false, noSubmit: false
    )
    let rMinDry = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha",
        text: "minimized dry check", dryRun: true, allowFlash: false, noSubmit: false
    )
    expect("r10_minimized_window_no_flash_never_unminimizes",
           !rMin.ok && rMin.detail == "preflight_window_hidden_no_flash"
           && !rMinDry.ok && rMinDry.detail == "preflight_window_hidden_no_flash"
           && win.minimized == true && SimEnv.axWrites == 0 && SimEnv.focusCalls == 0,
           "detail=\(rMin.detail ?? "") dry=\(rMinDry.detail ?? "") minimized=\(win.minimized)")
    win.minimized = false
}

// D4. 新版会话切换规则（反转旧 R10 盲切断言）：
//   - D4a: 原会话不可识别时，后台亦绝不盲切，转安全等待（preflight_session_not_matched，0 点击/按压/写入）；
//   - D4b: 前台目标宿主即使原会话唯一可恢复，也绝不自动切会话（preflight_session_not_matched，0 点击/按压/写入）；
//   - D4c: 后台且原会话唯一可识别并可恢复时，无抬窗 SkyLight 临时切往 B 投递，随后自动恢复原会话 A 并核实恢复（零抢焦点、零剪贴板）。
do {
    // D4a: 反转旧盲切断言——仅有未选中目标行、无唯一可识别原会话时必须拒绝切换
    let appUnrestorable = AXUIElement(role: "AXApplication")
    let winUnrestorable = AXUIElement(role: "AXWindow", title: "Antigravity", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sbU = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    sbU.subrole = "AXLandmarkNavigation"
    let rowTargetU = AXUIElement(role: "AXRow", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    let cellU = AXUIElement(role: "AXCell", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    cellU.add(AXUIElement(role: "AXStaticText", value: "TargetChat", frame: RectDTO(x: 16, y: 126, width: 140, height: 20)))
    rowTargetU.add(cellU); sbU.add(rowTargetU)
    let inputU = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    winUnrestorable.add(sbU); winUnrestorable.add(inputU); appUnrestorable.windows = [winUnrestorable]
    SimEnv.reset(appUnrestorable)
    configure(.sky, inputU)
    var clickedU = 0
    SimEnv.onSkyClick = { _, _ in clickedU += 1; rowTargetU.selected = true; return true }
    let resU = AXTreeReader.backgroundSendDetailed(
        appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetChat",
        text: "不可恢复原会话禁止盲切", allowFlash: false, noSubmit: false
    )
    expect("r15fix_d4a_unrestorable_original_blocks_blind_switch",
           !resU.actionResult.ok && resU.actionResult.detail == "preflight_session_not_matched"
           && !resU.switchReport.sessionSwitched
           && resU.switchReport.switchDecision.hasPrefix("blocked_original_unidentifiable:")
           && !rowTargetU.selected && clickedU == 0 && SimEnv.pressCount == 0 && SimEnv.skyClickCount == 0
           && SimEnv.skylightChunkCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(resU.actionResult.detail ?? "") decision=\(resU.switchReport.switchDecision) press=\(SimEnv.pressCount) skyClick=\(SimEnv.skyClickCount)")

    // D4b + D4c: 构造带唯一可恢复原会话 OrigChatA 与目标会话 TargetChat 的完整侧栏夹具
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "Antigravity", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    sidebar.subrole = "AXLandmarkNavigation"
    let rowOrig = AXUIElement(role: "AXRow", title: "OrigChatA", value: "", frame: RectDTO(x: 8, y: 80, width: 240, height: 32))
    rowOrig.selected = true
    rowOrig.onPress = { .success } // 模拟 Electron 侧栏 AXPress 不切路由，由无抬窗 SkyLight 点击完成
    let rowTarget = AXUIElement(role: "AXRow", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    rowTarget.selected = false
    rowTarget.onPress = { .success }
    let cell = AXUIElement(role: "AXCell", title: "", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    cell.add(AXUIElement(role: "AXStaticText", value: "TargetChat", frame: RectDTO(x: 16, y: 126, width: 140, height: 20)))
    rowTarget.add(cell); sidebar.add(rowOrig); sidebar.add(rowTarget)
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    win.add(sidebar); win.add(input); app.windows = [win]

    // D4b: 前台目标宿主绝不自动切会话
    SimEnv.reset(app)
    configure(.sky, input)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
    var fgClicks = 0
    SimEnv.onSkyClick = { _, _ in fgClicks += 1; return true }
    let resFg = AXTreeReader.backgroundSendDetailed(
        appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetChat",
        text: "前台绝不切会话", allowFlash: false, noSubmit: false
    )
    expect("r15fix_d4b_foreground_host_never_auto_switches_session",
           !resFg.actionResult.ok && resFg.actionResult.detail == "preflight_session_not_matched"
           && !resFg.switchReport.sessionSwitched && resFg.switchReport.switchDecision == "blocked_foreground"
           && rowOrig.selected && !rowTarget.selected && fgClicks == 0 && SimEnv.pressCount == 0
           && SimEnv.skylightChunkCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(resFg.actionResult.detail ?? "") decision=\(resFg.switchReport.switchDecision) origSel=\(rowOrig.selected) targetSel=\(rowTarget.selected)")

    // D4c: 后台唯一可信且可恢复时临时切 B 投递并自动恢复原会话 A 且核实恢复
    SimEnv.reset(app)
    configure(.sky, input)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var buf = ""
    var submittedBySession: [(String, String)] = []
    var switchToTargetClicks = 0
    var restoreToOrigClicks = 0
    SimEnv.onSkyClick = { x, y in
        if x >= 8 && x <= 248 && y >= 120 && y <= 152 {
            switchToTargetClicks += 1
            rowOrig.selected = false
            rowTarget.selected = true
            return true
        }
        if x >= 8 && x <= 248 && y >= 80 && y <= 112 {
            restoreToOrigClicks += 1
            rowTarget.selected = false
            rowOrig.selected = true
            return true
        }
        return true
    }
    SimEnv.onSkylightChunk = { buf += $0 }
    SimEnv.onReadValue = { elem in elem === input ? buf : nil }
    SimEnv.onSkylightReturn = {
        let curSess = rowTarget.selected ? "TargetChat" : (rowOrig.selected ? "OrigChatA" : "Unknown")
        submittedBySession.append((curSess, buf))
        buf = ""
    }
    let resBg = AXTreeReader.backgroundSendDetailed(
        appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetChat",
        text: "后台切会话并自动恢复", allowFlash: false, noSubmit: false
    )
    expect("r15fix_d4c_bg_skylight_temp_switch_deliver_and_restore_original_verified",
           !resBg.actionResult.ok && resBg.actionResult.detail == "submit_unconfirmed_skylight_cleared"
           && switchToTargetClicks == 1 && restoreToOrigClicks == 1
           && rowOrig.selected && !rowTarget.selected
           && submittedBySession.count == 1 && submittedBySession[0].0 == "TargetChat" && submittedBySession[0].1 == "后台切会话并自动恢复"
           && resBg.switchReport.sessionSwitched && resBg.switchReport.originalSessionRestored
           && resBg.switchReport.restoreVerified && resBg.switchReport.originalSessionLabel == "OrigChatA"
           && resBg.switchReport.switchDecision == "switched_and_restored_verified"
           && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
           "detail=\(resBg.actionResult.detail ?? "") sw=\(switchToTargetClicks) rst=\(restoreToOrigClicks) orig=\(rowOrig.selected) tgt=\(rowTarget.selected) report=\(resBg.switchReport)")
}

// D5. R10 ChatGPT/Codex Desktop 主文档 AXWebArea 标题精确匹配与防串会话（AXWindow 固定 "ChatGPT"，真会话名在主 AXWebArea）
do {
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ChatGPT", frame: RectDTO(x: 0, y: 0, width: 1470, height: 825))
    let web = AXUIElement(role: "AXWebArea", title: "客观评价 agent-synapse 项目", frame: RectDTO(x: 0, y: 0, width: 1470, height: 825))
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 500, y: 740, width: 700, height: 40))
    web.add(input); win.add(web); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, input)
    let drOk = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "客观评价 agent-synapse 项目",
        text: "probe", dryRun: true, allowFlash: false
    )
    let drWrong = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "另一个会话",
        text: "probe", dryRun: true, allowFlash: false
    )
    expect("r10_chatgpt_webarea_document_title_match_and_mismatch",
           drOk.ok && (drOk.detail ?? "").hasPrefix("dry_run_ready:")
           && !drWrong.ok && drWrong.detail == "preflight_session_not_matched",
           "ok=\(drOk.ok) okDet=\(drOk.detail ?? "") wrongOk=\(drWrong.ok) wrongDet=\(drWrong.detail ?? "")")

    // 多窗场景（例如同时存在浮窗 Computer Use Controls + 主文档 AXWebArea 匹配会话）能精确唯一命中主窗口
    let floatPanel = AXUIElement(role: "AXWindow", title: "Computer Use Controls", frame: RectDTO(x: 1180, y: 33, width: 332, height: 245))
    app.windows = [floatPanel, win]
    SimEnv.reset(app)
    configure(.sky, input)
    let drMulti = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "客观评价 agent-synapse 项目",
        text: "probe", dryRun: true, allowFlash: false
    )
    expect("r10_chatgpt_multiwindow_webarea_disambiguation",
           drMulti.ok && (drMulti.detail ?? "").hasPrefix("dry_run_ready:"),
           "ok=\(drMulti.ok) detail=\(drMulti.detail ?? "")")
}

// C9. 主动跳转（jumpToRunningAppSession）：唯一合法侧栏行成功、已选中不重按、点击回退核验、失败拒认、无归属/歧义零焦点拒绝
do {
    // 9a. 唯一合法侧栏行未选中 + 旁有 Send 按钮与旧草稿 -> 仅按真实侧栏行，不按 Send 按钮，草稿不提交
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "ZCode", frame: RectDTO(x: 0, y: 0, width: 1000, height: 800))
    let sidebar = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    sidebar.domClasses = ["sidebar-session-list"]
    let rowSend = AXUIElement(role: "AXLink", title: "", value: "", frame: RectDTO(x: 12, y: 150, width: 220, height: 32))
    rowSend.add(AXUIElement(role: "AXStaticText", value: "Send", frame: RectDTO(x: 16, y: 156, width: 80, height: 20)))
    let sendBtn = AXUIElement(role: "AXButton", title: "Send", frame: RectDTO(x: 330, y: 705, width: 30, height: 30))
    let input = AXUIElement(role: "AXTextArea", value: "stale-draft", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
    var btnPressed = 0
    var rowPressed = 0
    sendBtn.onPress = { btnPressed += 1; input.value = ""; return .success }
    rowSend.onPress = { rowPressed += 1; rowSend.selected = true; return .success }
    sidebar.add(rowSend); win.add(sidebar); win.add(sendBtn); win.add(input); app.windows = [win]

    SimEnv.reset(app)
    let j1 = AXTreeReader.jumpToRunningAppSession(appName: "ZCode", pid: 1, sessionTitle: "Send")
    expect("r9_jump_unique_verified_sidebar_row",
           j1.ok && j1.detail == "ax_pressed_sidebar_session"
           && rowPressed == 1 && btnPressed == 0 && input.value == "stale-draft" && SimEnv.clickCount == 0,
           "ok=\(j1.ok) detail=\(j1.detail ?? "") row=\(rowPressed) btn=\(btnPressed)")

    // 9b. 已选中时直接返回 already_selected_sidebar_session，不再重复按压
    SimEnv.reset(app)
    let j2 = AXTreeReader.jumpToRunningAppSession(appName: "ZCode", pid: 1, sessionTitle: "Send")
    expect("r9_jump_already_selected_no_repress",
           j2.ok && j2.detail == "already_selected_sidebar_session" && SimEnv.pressCount == 0 && SimEnv.clickCount == 0,
           "ok=\(j2.ok) detail=\(j2.detail ?? "") press=\(SimEnv.pressCount)")

    // 9c. AXPress 返回成功但不切会话，仅在 click 唯一合法行中心后切换成功 -> 核验通过
    rowSend.selected = false
    rowSend.onPress = { .success }
    SimEnv.reset(app)
    var clickedPt: (Double, Double)? = nil
    SimEnv.onClick = { x, y in
        clickedPt = (x, y)
        if x >= 12 && x <= 232 && y >= 150 && y <= 182 {
            rowSend.selected = true
        }
    }
    let j3 = AXTreeReader.jumpToRunningAppSession(appName: "ZCode", pid: 1, sessionTitle: "Send")
    expect("r9_jump_click_fallback_verified_row_center",
           j3.ok && j3.detail == "ax_pressed_sidebar_session"
           && SimEnv.clickCount == 1 && btnPressed == 0 && clickedPt != nil,
           "ok=\(j3.ok) detail=\(j3.detail ?? "") clicks=\(SimEnv.clickCount)")

    // 9d. AXPress 和 click 均未使会话生效 -> 必须拒绝 session_switch_not_confirmed，不可伪报成功
    rowSend.selected = false
    SimEnv.reset(app)
    let j4 = AXTreeReader.jumpToRunningAppSession(appName: "ZCode", pid: 1, sessionTitle: "Send")
    expect("r9_jump_unconfirmed_switch_rejected",
           !j4.ok && j4.detail == "session_switch_not_confirmed" && btnPressed == 0,
           "ok=\(j4.ok) detail=\(j4.detail ?? "")")
}

do {
    // 9e. 主动跳转无精确归属（仅 Send 按钮）与多窗同名歧义：绝不抢焦点、绝不降级 focused_app_only
    let env = makeSendCollisionApp(initialDraft: "stale-draft")
    SimEnv.reset(env.app)
    let jMissing = AXTreeReader.jumpToRunningAppSession(appName: "Editor", pid: 1, sessionTitle: "Send")
    expect("r9_jump_rejects_button_only_without_focus_steal",
           !jMissing.ok && jMissing.detail == "session_not_matched"
           && SimEnv.focusCalls == 0 && SimEnv.pressCount == 0 && SimEnv.clickCount == 0
           && env.submitted().isEmpty && env.input.value == "stale-draft",
           "ok=\(jMissing.ok) detail=\(jMissing.detail ?? "") focus=\(SimEnv.focusCalls) press=\(SimEnv.pressCount)")

    let app2 = AXUIElement(role: "AXApplication")
    let w1 = AXUIElement(role: "AXWindow", title: "Send - Workspace A")
    let w2 = AXUIElement(role: "AXWindow", title: "Send - Workspace B")
    app2.windows = [w1, w2]
    SimEnv.reset(app2)
    let jAmbWin = AXTreeReader.jumpToRunningAppSession(appName: "Editor", pid: 1, sessionTitle: "Send")
    expect("r9_jump_rejects_ambiguous_windows_without_focus_steal",
           !jAmbWin.ok && jAmbWin.detail == "ambiguous_window_title"
           && SimEnv.focusCalls == 0 && SimEnv.pressCount == 0 && SimEnv.raiseCount == 0,
           "ok=\(jAmbWin.ok) detail=\(jAmbWin.detail ?? "") focus=\(SimEnv.focusCalls)")

    let app3 = AXUIElement(role: "AXApplication")
    let wUnique = AXUIElement(role: "AXWindow", title: "Send - Editor")
    app3.windows = [wUnique]
    SimEnv.reset(app3)
    let jUniqueWin = AXTreeReader.jumpToRunningAppSession(appName: "Editor", pid: 1, sessionTitle: "Send")
    expect("r9_jump_unique_window_title_raises_cleanly",
           jUniqueWin.ok && jUniqueWin.detail == "raised_matching_window"
           && SimEnv.focusCalls == 1 && SimEnv.raiseCount == 1 && SimEnv.pressCount == 0,
           "ok=\(jUniqueWin.ok) detail=\(jUniqueWin.detail ?? "") focus=\(SimEnv.focusCalls) raise=\(SimEnv.raiseCount)")
}

// 10. R10 Follow-up：精简自动回传单次 AX 写入、SkyLight 4 块完整后台提交、写前切入零残文、写中切入与混入用户草稿严禁盲删/继续提交
do {
    let compactWake = "【Synapse】agy 已完成：synapse result ee100007000000000000000000000000"

    func makeFollowupApp() -> (AXUIElement, AXUIElement) {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "Alpha")
        let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 700, width: 600, height: 60))
        win.add(input); app.windows = [win]
        return (app, input)
    }

    // 10a. 正例 1：原生可 AXSetValue 输入框单次写入提交（0 分块、0 剪贴板、0 抢焦点）
    let (appAx, taAx) = makeFollowupApp()
    SimEnv.reset(appAx)
    configure(.ax, taAx)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var axSubmitted = 0
    SimEnv.onPidReturn = { axSubmitted += 1; taAx.value = "" }
    let rAx = AXTreeReader.backgroundSend(
        appName: "Editor", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_followup_compact_wake_single_shot_ax_submit",
           !rAx.ok && rAx.detail == "submit_unconfirmed_pid_cleared"
           && SimEnv.axWrites == 1 && SimEnv.skylightChunkCount == 0 && SimEnv.pidChunkCount == 0
           && axSubmitted == 1 && (taAx.value ?? "").isEmpty
           && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
           "detail=\(rAx.detail ?? "") axW=\(SimEnv.axWrites) skyC=\(SimEnv.skylightChunkCount) sub=\(axSubmitted)")

    // 10b. 正例 2：富文本 Electron/ProseMirror 输入框稳定后台完整提交（64 UTF-16 单元仅 4 块，对比旧 211 单元 14 块）
    let (appSky, taSky) = makeFollowupApp()
    SimEnv.reset(appSky)
    configure(.sky, taSky)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var skyBuf = ""
    var skySubmitted = 0
    SimEnv.onSkylightChunk = { chunk in skyBuf += chunk }
    SimEnv.onReadValue = { elem in elem === taSky ? skyBuf : nil }
    SimEnv.onSkylightReturn = { skySubmitted += 1; skyBuf = "" }
    let rSky = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_followup_compact_wake_bg_skylight_complete_4_chunks",
           !rSky.ok && rSky.detail == "submit_unconfirmed_skylight_cleared"
           && SimEnv.skylightChunkCount == 4 && skySubmitted == 1 && skyBuf.isEmpty
           && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
           "detail=\(rSky.detail ?? "") chunks=\(SimEnv.skylightChunkCount) sub=\(skySubmitted) rem=\(skyBuf.count)")

    // 10c. 反例 1（写前冲突）：写前准备阶段用户切入目标 App -> 在第 1 块前立即 deferred_busy，0 分块、0 残文、0 提交
    let (appPre, taPre) = makeFollowupApp()
    SimEnv.reset(appPre)
    configure(.sky, taPre)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var preBuf = ""
    var preSub = 0
    var preDel = 0
    SimEnv.onSkyClick = { _, _ in
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
        return true
    }
    SimEnv.onSkylightChunk = { chunk in preBuf += chunk }
    SimEnv.onReadValue = { elem in elem === taPre ? preBuf : nil }
    SimEnv.onSkylightReturn = { preSub += 1 }
    SimEnv.onDelete = { preDel += 1 }
    let rPre = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_followup_prewrite_user_switch_zero_residue",
           !rPre.ok && rPre.detail == "deferred_busy"
           && SimEnv.skylightChunkCount == 0 && preBuf.isEmpty && preSub == 0
           && preDel == 0 && SimEnv.focusCalls == 0,
           "detail=\(rPre.detail ?? "") chunks=\(SimEnv.skylightChunkCount) rem=\(preBuf.count) sub=\(preSub)")

    // 10d. 反例 2（写中切入）：第 1 块写出后用户切入目标 App -> 立即中止 write_unverified_user_input_detected，0 提交、0 盲删残文
    let (appMid, taMid) = makeFollowupApp()
    SimEnv.reset(appMid)
    configure(.sky, taMid)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var midBuf = ""
    var midSub = 0
    var midDel = 0
    SimEnv.onSkylightChunk = { chunk in
        midBuf += chunk
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
    }
    SimEnv.onReadValue = { elem in elem === taMid ? midBuf : nil }
    SimEnv.onSkylightReturn = { midSub += 1 }
    SimEnv.onDelete = { midDel += 1 }
    let rMid = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_followup_midwrite_user_switch_aborts_no_delete_no_submit",
           !rMid.ok && rMid.detail == "write_unverified_user_input_detected"
           && SimEnv.skylightChunkCount == 1 && midSub == 0 && midDel == 0
           && !midBuf.isEmpty && midBuf.count < compactWake.count && SimEnv.focusCalls == 0,
           "detail=\(rMid.detail ?? "") chunks=\(SimEnv.skylightChunkCount) sub=\(midSub) del=\(midDel) rem=\(midBuf.count)")

    // 10e. 反例 3（写中混入用户草稿）：第 1 块写出后输入框混入用户草稿 -> 立即 chunk_overwrite_detected，0 提交、0 盲删，完整保留用户草稿
    let (appMix, taMix) = makeFollowupApp()
    SimEnv.reset(appMix)
    configure(.sky, taMix)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var mixBuf = ""
    var mixSub = 0
    var mixDel = 0
    SimEnv.onSkylightChunk = { chunk in
        mixBuf += chunk + "用户草稿"
    }
    SimEnv.onReadValue = { elem in elem === taMix ? mixBuf : nil }
    SimEnv.onSkylightReturn = { mixSub += 1 }
    SimEnv.onDelete = { mixDel += 1 }
    let rMix = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("r10_followup_midwrite_user_draft_mixed_aborts_preserves_draft",
           !rMix.ok && rMix.detail == "chunk_overwrite_detected"
           && SimEnv.skylightChunkCount == 1 && mixSub == 0 && mixDel == 0
           && mixBuf.contains("用户草稿") && SimEnv.focusCalls == 0,
           "detail=\(rMix.detail ?? "") chunks=\(SimEnv.skylightChunkCount) sub=\(mixSub) del=\(mixDel) buf=\(mixBuf)")

    // 10f. 残文专项全维度矩阵防回退：每一块后切入（16/32/48）、写完与提交间切入（64）、写前同文草稿、写完后混入用户草稿、写前/写中附件与会话变更
    for cutUnits in [16, 32, 48, 64] {
        let (appCut, taCut) = makeFollowupApp()
        SimEnv.reset(appCut)
        configure(.sky, taCut)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var cBuf = ""
        var cSub = 0
        var cDel = 0
        SimEnv.onSkylightChunk = { chunk in
            cBuf += chunk
            if cBuf.utf16.count == cutUnits {
                NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
            }
        }
        SimEnv.onReadValue = { elem in elem === taCut ? cBuf : nil }
        SimEnv.onSkylightReturn = { cSub += 1 }
        SimEnv.onDelete = { cDel += 1 }
        let rCut = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
            allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("residue_matrix_switch_after_\(cutUnits)_units",
               !rCut.ok && rCut.detail == "write_unverified_user_input_detected"
               && cBuf.utf16.count == cutUnits && cSub == 0 && cDel == 0
               && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
               "cut=\(cutUnits) detail=\(rCut.detail ?? "") res=\(cBuf.utf16.count) sub=\(cSub) del=\(cDel)")
    }

    // 10g. 写前同文用户草稿：输入框已有与回传完全相同的用户草稿 -> preflight_draft_not_empty，0 写入、0 提交、0 删除、用户原文完好
    let (appSame, taSame) = makeFollowupApp()
    taSame.value = compactWake
    SimEnv.reset(appSame)
    configure(.sky, taSame)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var sameSub = 0
    var sameDel = 0
    SimEnv.onSkylightReturn = { sameSub += 1 }
    SimEnv.onDelete = { sameDel += 1 }
    let rSame = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("residue_matrix_prewrite_same_text_user_draft_untouched",
           !rSame.ok && rSame.detail == "preflight_draft_not_empty"
           && SimEnv.skylightChunkCount == 0 && sameSub == 0 && sameDel == 0
           && taSame.value == compactWake && SimEnv.focusCalls == 0,
           "detail=\(rSame.detail ?? "") chunks=\(SimEnv.skylightChunkCount) sub=\(sameSub) val=\(taSame.value ?? "")")

    // 10h. 写完第 4 块后、提交前混入用户草稿 -> text_truncated_or_mismatch，0 提交、0 盲删、用户草稿完整保留
    let (appPostMix, taPostMix) = makeFollowupApp()
    SimEnv.reset(appPostMix)
    configure(.sky, taPostMix)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var pmBuf = ""
    var pmSub = 0
    var pmDel = 0
    SimEnv.onSkylightChunk = { chunk in
        pmBuf += chunk
        if pmBuf.utf16.count == compactWake.utf16.count {
            pmBuf += "LOCAL-USER-DRAFT"
        }
    }
    SimEnv.onReadValue = { elem in elem === taPostMix ? pmBuf : nil }
    SimEnv.onSkylightReturn = { pmSub += 1 }
    SimEnv.onDelete = { pmDel += 1 }
    let rPostMix = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("residue_matrix_postwrite_mixed_user_draft_preserved",
           !rPostMix.ok && rPostMix.detail == "text_truncated_or_mismatch"
           && pmSub == 0 && pmDel == 0 && pmBuf.hasSuffix("LOCAL-USER-DRAFT") && SimEnv.focusCalls == 0,
           "detail=\(rPostMix.detail ?? "") sub=\(pmSub) del=\(pmDel) buf=\(pmBuf)")

    // 10i. 写中新增附件与写中会话标题变更 -> 严格中止、0 提交、0 盲删
    let (appAtt, taAtt) = makeFollowupApp()
    SimEnv.reset(appAtt)
    configure(.sky, taAtt)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var attBuf = ""
    var attSub = 0
    var attDel = 0
    SimEnv.onSkylightChunk = { chunk in
        attBuf += chunk
        if attBuf.utf16.count == 16 {
            let chip = AXUIElement(role: "AXButton", title: "Remove attachment", frame: RectDTO(x: 410, y: 710, width: 20, height: 20))
            taAtt.add(chip)
        }
    }
    SimEnv.onReadValue = { elem in elem === taAtt ? attBuf : nil }
    SimEnv.onSkylightReturn = { attSub += 1 }
    SimEnv.onDelete = { attDel += 1 }
    let rAtt = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("residue_matrix_midwrite_attachment_added_aborts_safely",
           !rAtt.ok && rAtt.detail == "write_unverified_attachments_changed"
           && attSub == 0 && attDel == 0 && SimEnv.focusCalls == 0,
           "detail=\(rAtt.detail ?? "") sub=\(attSub) del=\(attDel)")

    let (appSess, taSess) = makeFollowupApp()
    let winSess = appSess.windows[0]
    SimEnv.reset(appSess)
    configure(.sky, taSess)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    var sBuf = ""
    var sSub = 0
    var sDel = 0
    SimEnv.onSkylightChunk = { chunk in
        sBuf += chunk
        if sBuf.utf16.count == 16 {
            winSess.title = "OtherSession"
        }
    }
    SimEnv.onReadValue = { elem in elem === taSess ? sBuf : nil }
    SimEnv.onSkylightReturn = { sSub += 1 }
    SimEnv.onDelete = { sDel += 1 }
    let rSess = AXTreeReader.backgroundSend(
        appName: "ChatGPT", pid: 1, windowTitle: "Alpha", sessionTitle: "Alpha", text: compactWake,
        allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
    )
    expect("residue_matrix_midwrite_session_changed_aborts_safely",
           !rSess.ok && rSess.detail == "write_unverified_session_changed"
           && sSub == 0 && sDel == 0 && SimEnv.focusCalls == 0,
           "detail=\(rSess.detail ?? "") sub=\(sSub) del=\(sDel)")
}

// 11. Last-Mile 冷启动会话定位与 25 字符截断标题精确核验回归
do {
    // 11a. Antigravity 窗口标题超过 25 字符被截断为 "<前25字>..."，主 AXWebArea 保留完整会话标题：
    //      完整目标会话必须命中，同前 25 字但后缀不同的另一会话必须拒绝（零串会话）
    let fullTarget = "Antigravity冷启动超长会话标题精确核验测试Alpha"
    let otherSamePrefix = "Antigravity冷启动超长会话标题精确核验测试Beta"
    let truncatedWinTitle = String(fullTarget.prefix(25)) + "..."
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: truncatedWinTitle, frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
    let web = AXUIElement(role: "AXWebArea", title: fullTarget + " - Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 720, width: 640, height: 56))
    web.add(input); win.add(web); app.windows = [win]
    SimEnv.reset(app)
    configure(.sky, input)

    let drHit = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: fullTarget, sessionTitle: fullTarget,
        text: "probe", dryRun: true, allowFlash: false
    )
    let drOther = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: otherSamePrefix, sessionTitle: otherSamePrefix,
        text: "probe", dryRun: true, allowFlash: false
    )
    expect("coldstart_truncated_25char_window_title_disambiguates_via_webarea",
           drHit.ok && (drHit.detail ?? "").hasPrefix("dry_run_ready:")
           && !drOther.ok && drOther.detail == "window_title_not_matched",
           "hit=\(drHit.detail ?? "") other=\(drOther.detail ?? "")")

    // 11b. 冷启动落在首页 "Antigravity"、目标原会话 "AgentSynapse" 位于 AXLandmarkNavigation 侧栏且未选中：
    //      - bg-send --dry-run 保持只读返回 preflight_session_not_matched（0 点击、0 AXPress）
    //      - prepareSessionComposerForColdStart(allowSidebarSwitch: true) 无抬窗后台切入目标原会话并核验空输入框就绪（0 抢焦点、0 剪贴板）
    //      - 若首页输入框已有用户草稿，prepareSessionComposerForColdStart 绝不切走会话
    let coldApp = AXUIElement(role: "AXApplication")
    let coldWin = AXUIElement(role: "AXWindow", title: "Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
    let coldWeb = AXUIElement(role: "AXWebArea", title: "Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
    let nav = AXUIElement(role: "AXGroup", desc: "边栏", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    nav.subrole = "AXLandmarkNavigation"
    let linkTarget = AXUIElement(role: "AXLink", desc: "AgentSynapse", value: "", frame: RectDTO(x: 12, y: 180, width: 230, height: 32))
    let linkOther = AXUIElement(role: "AXLink", desc: "ZCode Long Session Layout...", value: "", frame: RectDTO(x: 12, y: 220, width: 230, height: 32))
    nav.add(linkTarget); nav.add(linkOther)
    let coldInput = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 720, width: 650, height: 56))
    coldWeb.add(nav); coldWeb.add(coldInput); coldWin.add(coldWeb); coldApp.windows = [coldWin]

    SimEnv.reset(coldApp)
    configure(.sky, coldInput)
    let drBefore = AXTreeReader.backgroundSend(
        appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "AgentSynapse",
        text: "probe", dryRun: true, allowFlash: false
    )
    expect("coldstart_dry_run_remains_readonly_on_home_screen",
           !drBefore.ok && drBefore.detail == "preflight_session_not_matched"
           && SimEnv.pressCount == 0 && SimEnv.clickCount == 0 && SimEnv.focusCalls == 0,
           "detail=\(drBefore.detail ?? "") press=\(SimEnv.pressCount)")

    // 首页存在草稿时拒绝在冷启准备阶段切换会话
    coldInput.value = "user-home-draft"
    SimEnv.reset(coldApp)
    configure(.sky, coldInput)
    let blockedByDraft = AXTreeReader.prepareSessionComposerForColdStart(
        appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "AgentSynapse",
        allowFlash: false, allowSidebarSwitch: true
    )
    expect("coldstart_prepare_refuses_switch_when_home_has_draft",
           !blockedByDraft.ready && !blockedByDraft.switched && blockedByDraft.detail == "preflight_session_not_matched"
           && SimEnv.pressCount == 0 && SimEnv.focusCalls == 0,
           "ready=\(blockedByDraft.ready) detail=\(blockedByDraft.detail)")

    // 新版规则（冷启动不代切）：即便首页无草稿且传入 allowSidebarSwitch=true，冷启准备也全程只读、绝不代切侧栏会话；
    // 仅当目标原会话本身已处于活跃态时才返回 ready=true, switched=false
    coldInput.value = ""
    linkTarget.onPress = { .success }
    SimEnv.reset(coldApp)
    configure(.sky, coldInput)
    var skyClicks = 0
    SimEnv.onSkyClick = { x, y in
        if x >= 12 && x <= 242 && y >= 180 && y <= 212 {
            skyClicks += 1
            linkTarget.selected = true
            coldWin.title = "AgentSynapse"
            coldWeb.title = "AgentSynapse"
        }
        return true
    }
    let prepBlocked = AXTreeReader.prepareSessionComposerForColdStart(
        appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "AgentSynapse",
        allowFlash: false, allowSidebarSwitch: true
    )
    expect("coldstart_prepare_never_switches_sidebar_even_when_requested",
           !prepBlocked.ready && !prepBlocked.switched && prepBlocked.detail == "preflight_session_not_matched"
           && !linkTarget.selected && skyClicks == 0 && SimEnv.pressCount == 0 && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
           "ready=\(prepBlocked.ready) switched=\(prepBlocked.switched) detail=\(prepBlocked.detail) skyClicks=\(skyClicks) press=\(SimEnv.pressCount)")

    linkTarget.selected = true
    coldWin.title = "AgentSynapse"
    coldWeb.title = "AgentSynapse"
    SimEnv.reset(coldApp)
    configure(.sky, coldInput)
    let prepAlreadyMatched = AXTreeReader.prepareSessionComposerForColdStart(
        appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "AgentSynapse",
        allowFlash: false, allowSidebarSwitch: true
    )
    expect("coldstart_prepare_ready_when_already_on_target_session",
           prepAlreadyMatched.ready && !prepAlreadyMatched.switched && prepAlreadyMatched.detail.hasPrefix("dry_run_ready:")
           && SimEnv.pressCount == 0 && SimEnv.skyClickCount == 0 && SimEnv.focusCalls == 0,
           "ready=\(prepAlreadyMatched.ready) switched=\(prepAlreadyMatched.switched) detail=\(prepAlreadyMatched.detail)")
}

// =========================================================================
// Section 12: R12 生产冷启动决策引擎（DesktopActor.evaluateAndExecuteLaunch）全反例回归
// =========================================================================
do {
    final class SimLaunchRig {
        var nowMsValue = 0
        var frontName = "ChatGPT"
        var frontPid: Int32 = 37710
        var runningCandidate: DesktopActor.LaunchRunningCandidate? = nil
        var alivePids: Set<Int32> = []
        var hiddenPids: Set<Int32> = []
        var windowCounts: [Int32: Int] = [:]
        var bundleInfo = DesktopActor.LaunchBundleInspection(
            found: true,
            observedBundleId: "com.google.antigravity",
            hasPackagedSelfActivationRisk: true,
            riskGuidance: "packaged Antigravity self-activates on window creation"
        )
        var trackedPid: Int32 = 0
        var activationObserved = false
        var openCalls = 0
        var unhideCalls = 0
        var prepCalls = 0
        var pollCalls = 0
        var onCountWindows: ((Int32) -> Void)? = nil
        var onOpen: (() -> DesktopActor.LaunchSpawnOutcome)? = nil
        var onPrep: ((Int32, String, Bool) -> DesktopActor.LaunchComposerPrepOutcome)? = nil
        var onPoll: ((Int) -> Void)? = nil

        func makeHooks() -> DesktopActor.LaunchFlowHooks {
            DesktopActor.LaunchFlowHooks(
                frontmostSnapshot: { (self.frontName, self.frontPid) },
                resolveRunningCandidate: { self.runningCandidate },
                isPidAlive: { self.alivePids.contains($0) },
                isPidHidden: { self.hiddenPids.contains($0) },
                unhidePid: { pid in
                    self.unhideCalls += 1
                    self.hiddenPids.remove(pid)
                },
                ensureAccessibility: { _ in },
                countWindows: { pid in
                    self.onCountWindows?(pid)
                    return self.windowCounts[pid] ?? 0
                },
                inspectBundle: { self.bundleInfo },
                setTrackedPid: { self.trackedPid = $0 },
                readActivationObserved: { self.activationObserved },
                openApplication: {
                    self.openCalls += 1
                    if let custom = self.onOpen {
                        return custom()
                    }
                    let pid: Int32 = 97018
                    self.alivePids.insert(pid)
                    self.hiddenPids.insert(pid)
                    self.windowCounts[pid] = 1
                    return DesktopActor.LaunchSpawnOutcome(
                        pid: pid,
                        localizedName: "Antigravity",
                        bundleId: self.bundleInfo.observedBundleId,
                        errorMessage: nil
                    )
                },
                prepareComposer: { pid, name, allowSw in
                    self.prepCalls += 1
                    if let custom = self.onPrep {
                        return custom(pid, name, allowSw)
                    }
                    return DesktopActor.LaunchComposerPrepOutcome(ready: true, switched: false, detail: "dry_run_ready:skylight")
                },
                pollStep: { sec in
                    self.pollCalls += 1
                    self.nowMsValue += Int(sec * 1000.0)
                    self.onPoll?(self.pollCalls)
                },
                nowMs: { self.nowMsValue }
            )
        }
    }

    // 12a. 打包版 Antigravity 未运行 + 严格禁切窗（noActivate=true, allowSelfActivate=false）：
    //      必须在实际拉起前退避（openCalls == 0, launched == false, focusStolen == false）
    let rigColdRisk = SimLaunchRig()
    let rColdRisk = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigColdRisk.makeHooks()
    )
    expect("r12_packaged_agy_not_running_strict_blocks_before_launch",
           !rColdRisk.ok
           && rColdRisk.detail == "preflight_cold_start_focus_risk_no_flash"
           && rigColdRisk.openCalls == 0
           && !rColdRisk.launched
           && !rColdRisk.alreadyRunning
           && !rColdRisk.focusStolen
           && !rColdRisk.activationObserved
           && (rColdRisk.guidance ?? "").contains("Antigravity"),
           "detail=\(rColdRisk.detail) open=\(rigColdRisk.openCalls) launched=\(rColdRisk.launched)")

    // 12b. 打包版 Antigravity 已常驻后台但无窗口（windowCount == 0）+ 严格禁切窗：
    //      同样在实际 reopen 前退避（openCalls == 0, alreadyRunning == true, launched == false）
    let rigWindowless = SimLaunchRig()
    rigWindowless.runningCandidate = DesktopActor.LaunchRunningCandidate(
        pid: 4789, localizedName: "Antigravity", bundleId: "com.google.antigravity"
    )
    rigWindowless.alivePids = [4789]
    rigWindowless.windowCounts = [4789: 0]
    let rWindowless = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigWindowless.makeHooks()
    )
    expect("r12_packaged_agy_windowless_running_strict_blocks_before_reopen",
           !rWindowless.ok
           && rWindowless.detail == "preflight_windowless_reopen_focus_risk_no_flash"
           && rigWindowless.openCalls == 0
           && rWindowless.alreadyRunning
           && !rWindowless.launched
           && rWindowless.pid == 4789
           && !rWindowless.focusStolen,
           "detail=\(rWindowless.detail) open=\(rigWindowless.openCalls) already=\(rWindowless.alreadyRunning)")

    // 12c. 严格模式下打包版 Antigravity 已热态运行且有窗口（windowCount == 1）：绝不误拦正常热态投递
    let rigWarm = SimLaunchRig()
    rigWarm.runningCandidate = DesktopActor.LaunchRunningCandidate(
        pid: 4789, localizedName: "Antigravity", bundleId: "com.google.antigravity"
    )
    rigWarm.alivePids = [4789]
    rigWarm.windowCounts = [4789: 1]
    let rWarm = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigWarm.makeHooks()
    )
    expect("r12_packaged_agy_warm_running_with_window_succeeds_zero_launch",
           rWarm.ok
           && rWarm.detail == "already_running"
           && rigWarm.openCalls == 0
           && rWarm.alreadyRunning
           && !rWarm.launched
           && rWarm.composerReady
           && !rWarm.focusStolen,
           "ok=\(rWarm.ok) detail=\(rWarm.detail) open=\(rigWarm.openCalls)")

    // 12d. 从检查到实际拉起间进程消失（resolveRunningCandidate 命中后在读窗时进程退出）：
    //      不得误判已运行，也不得绕过风险拦截拉起新进程
    let rigVanish = SimLaunchRig()
    rigVanish.runningCandidate = DesktopActor.LaunchRunningCandidate(
        pid: 4789, localizedName: "Antigravity", bundleId: "com.google.antigravity"
    )
    rigVanish.alivePids = [4789]
    rigVanish.windowCounts = [4789: 1]
    rigVanish.onCountWindows = { pid in
        rigVanish.alivePids.remove(pid)
    }
    let rVanish = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigVanish.makeHooks()
    )
    expect("r12_process_disappears_mid_check_falls_back_to_prelaunch_risk_gate",
           !rVanish.ok
           && rVanish.detail == "preflight_cold_start_focus_risk_no_flash"
           && rigVanish.openCalls == 0
           && !rVanish.alreadyRunning
           && !rVanish.launched,
           "detail=\(rVanish.detail) open=\(rigVanish.openCalls) already=\(rVanish.alreadyRunning)")

    // 12e. 同名假宿主（磁盘包与运行态候选均为 com.fake.impostor）：在拉起前拒绝 bundle_mismatch，0 启动
    let rigFakeBundle = SimLaunchRig()
    rigFakeBundle.bundleInfo = DesktopActor.LaunchBundleInspection(
        found: true,
        observedBundleId: "com.fake.impostor",
        hasPackagedSelfActivationRisk: false,
        riskGuidance: nil
    )
    let rFakeBundle = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: false,
        allowSelfActivate: true,
        needComposerWait: true,
        hooks: rigFakeBundle.makeHooks()
    )
    let rigFakeRunning = SimLaunchRig()
    rigFakeRunning.runningCandidate = DesktopActor.LaunchRunningCandidate(
        pid: 6666, localizedName: "Antigravity", bundleId: "com.fake.impostor"
    )
    rigFakeRunning.alivePids = [6666]
    rigFakeRunning.windowCounts = [6666: 1]
    let rFakeRunning = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigFakeRunning.makeHooks()
    )
    expect("r12_same_named_impostor_host_rejected_before_launch_or_use",
           !rFakeBundle.ok && rFakeBundle.detail == "bundle_mismatch" && rigFakeBundle.openCalls == 0 && !rFakeBundle.launched
           && !rFakeRunning.ok && rFakeRunning.detail == "bundle_mismatch" && rigFakeRunning.openCalls == 0 && rigFakeRunning.prepCalls == 0,
           "bundle=\(rFakeBundle.detail) running=\(rFakeRunning.detail)")

    // 12f. 非严格模式（allowSelfActivate=true，即用户未传 --no-flash）：保留既有冷启动语义，正常拉起并准备输入框
    let rigNonStrict = SimLaunchRig()
    let rNonStrict = DesktopActor.evaluateAndExecuteLaunch(
        appName: "Antigravity",
        expectedBundleId: "com.google.antigravity",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: true,
        needComposerWait: true,
        hooks: rigNonStrict.makeHooks()
    )
    expect("r12_non_strict_mode_preserves_cold_start_capability",
           rNonStrict.ok
           && rNonStrict.detail == "launched_composer_ready"
           && rigNonStrict.openCalls == 1
           && rNonStrict.launched
           && rNonStrict.composerReady,
           "ok=\(rNonStrict.ok) detail=\(rNonStrict.detail) open=\(rigNonStrict.openCalls)")

    // 12g. 非目标宿主（无自激活风险，如 ZCode / 独立 AppKit 宿主）在严格模式下仍正常后台冷启动
    let rigOtherHost = SimLaunchRig()
    rigOtherHost.bundleInfo = DesktopActor.LaunchBundleInspection(
        found: true,
        observedBundleId: "dev.zcode.app",
        hasPackagedSelfActivationRisk: false,
        riskGuidance: nil
    )
    rigOtherHost.onOpen = {
        let pid: Int32 = 81234
        rigOtherHost.alivePids.insert(pid)
        rigOtherHost.hiddenPids.insert(pid)
        rigOtherHost.windowCounts[pid] = 1
        return DesktopActor.LaunchSpawnOutcome(pid: pid, localizedName: "ZCode", bundleId: "dev.zcode.app", errorMessage: nil)
    }
    let rOtherHost = DesktopActor.evaluateAndExecuteLaunch(
        appName: "ZCode",
        expectedBundleId: "dev.zcode.app",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigOtherHost.makeHooks()
    )
    expect("r12_non_target_host_strict_cold_start_remains_functional",
           rOtherHost.ok
           && rOtherHost.detail == "launched_composer_ready"
           && rigOtherHost.openCalls == 1
           && rigOtherHost.unhideCalls == 1
           && !rOtherHost.focusStolen
           && !rOtherHost.activationObserved,
           "ok=\(rOtherHost.ok) detail=\(rOtherHost.detail) focus=\(rOtherHost.focusStolen)")

    // 12h. 真实 truecold-focus.log 14:52:39.383 重放：应用仍处于 hidden=true 时抢占前台，必须立即中止且零输入框操作
    let rigHiddenSteal = SimLaunchRig()
    rigHiddenSteal.bundleInfo = DesktopActor.LaunchBundleInspection(
        found: true,
        observedBundleId: "dev.zcode.app",
        hasPackagedSelfActivationRisk: false,
        riskGuidance: nil
    )
    rigHiddenSteal.onOpen = {
        let pid: Int32 = 97018
        rigHiddenSteal.alivePids.insert(pid)
        rigHiddenSteal.hiddenPids.insert(pid) // 保持 hidden=true
        rigHiddenSteal.windowCounts[pid] = 1
        return DesktopActor.LaunchSpawnOutcome(pid: pid, localizedName: "ZCode", bundleId: "dev.zcode.app", errorMessage: nil)
    }
    rigHiddenSteal.onPoll = { step in
        if step == 1 {
            rigHiddenSteal.activationObserved = true
            rigHiddenSteal.frontName = "ZCode"
            rigHiddenSteal.frontPid = 97018
        }
    }
    let rHiddenSteal = DesktopActor.evaluateAndExecuteLaunch(
        appName: "ZCode",
        expectedBundleId: "dev.zcode.app",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigHiddenSteal.makeHooks()
    )
    expect("r12_activation_while_hidden_aborts_immediately_zero_composer_prep",
           !rHiddenSteal.ok
           && rHiddenSteal.detail == "launch_focus_stolen_no_flash"
           && rHiddenSteal.focusStolen
           && rHiddenSteal.activationObserved
           && !rHiddenSteal.composerReady
           && rigHiddenSteal.prepCalls == 0,
           "ok=\(rHiddenSteal.ok) detail=\(rHiddenSteal.detail) prep=\(rigHiddenSteal.prepCalls)")

    // 12i. 激活事件延迟到达（prepareComposer 已返回 ready 后的稳定复核窗口内才触发激活）：同样必须拦截返回 launch_focus_stolen_no_flash
    let rigLateSteal = SimLaunchRig()
    rigLateSteal.bundleInfo = DesktopActor.LaunchBundleInspection(
        found: true,
        observedBundleId: "dev.zcode.app",
        hasPackagedSelfActivationRisk: false,
        riskGuidance: nil
    )
    rigLateSteal.onOpen = {
        let pid: Int32 = 97099
        rigLateSteal.alivePids.insert(pid)
        rigLateSteal.hiddenPids.insert(pid)
        rigLateSteal.windowCounts[pid] = 1
        return DesktopActor.LaunchSpawnOutcome(pid: pid, localizedName: "ZCode", bundleId: "dev.zcode.app", errorMessage: nil)
    }
    rigLateSteal.onPrep = { _, _, _ in
        DesktopActor.LaunchComposerPrepOutcome(ready: true, switched: true, detail: "dry_run_ready:skylight")
    }
    rigLateSteal.onPoll = { _ in
        if rigLateSteal.prepCalls >= 1 {
            rigLateSteal.activationObserved = true
        }
    }
    let rLateSteal = DesktopActor.evaluateAndExecuteLaunch(
        appName: "ZCode",
        expectedBundleId: "dev.zcode.app",
        isolatedLaunch: false,
        waitWindowSeconds: 10.0,
        noActivate: true,
        allowSelfActivate: false,
        needComposerWait: true,
        hooks: rigLateSteal.makeHooks()
    )
    expect("r12_delayed_activation_after_composer_ready_still_aborts",
           !rLateSteal.ok
           && rLateSteal.detail == "launch_focus_stolen_no_flash"
           && rLateSteal.focusStolen
           && rLateSteal.activationObserved
           && !rLateSteal.composerReady,
           "ok=\(rLateSteal.ok) detail=\(rLateSteal.detail)")
}

// =========================================================================
// Section 13: R15fix 新版后台安全切回与会话保护全矩阵（前台禁切、后台唯一可恢复临时切 B→投递→核验恢复 A、
//             每步复核防用户接手/第三会话 C/草稿/附件、显式窗口消歧、成败超时取消异常、并发防切串）
// =========================================================================

private final class R15FixMultiSessionRig {
    let app: AXUIElement
    let win: AXUIElement
    let web: AXUIElement
    let sidebar: AXUIElement
    let input: AXUIElement
    let rowA: AXUIElement
    let rowB: AXUIElement
    let rowC: AXUIElement
    var draftsBySession: [String: String] = ["OrigA": "", "TargetB": "", "ThirdC": ""]
    var attachmentsBySession: [String: AXUIElement] = [:]
    var currentSession: String = "OrigA"
    var useSelectionFlag: Bool
    var useTitleUpdate: Bool
    var pressCounts: [String: Int] = ["OrigA": 0, "TargetB": 0, "ThirdC": 0]
    var submittedBySession: [(session: String, text: String)] = []
    var onSwitchEvent: ((String, String) -> Void)? = nil
    var blockRestoreSwitch = false
    var hideComposerOnB = false

    init(
        appTitle: String = "Antigravity",
        useSelectionFlag: Bool = true,
        useTitleUpdate: Bool = true,
        useWebTitleOnly: Bool = false
    ) {
        self.useSelectionFlag = useSelectionFlag
        self.useTitleUpdate = useTitleUpdate
        app = AXUIElement(role: "AXApplication")
        win = AXUIElement(
            role: "AXWindow",
            title: useWebTitleOnly ? appTitle : (useTitleUpdate ? "OrigA - \(appTitle)" : appTitle),
            frame: RectDTO(x: 0, y: 0, width: 1200, height: 800)
        )
        web = AXUIElement(
            role: "AXWebArea",
            title: useWebTitleOnly ? "OrigA" : (useTitleUpdate ? "OrigA - \(appTitle)" : ""),
            frame: RectDTO(x: 0, y: 0, width: 1200, height: 800)
        )
        sidebar = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
        sidebar.subrole = "AXLandmarkNavigation"
        rowA = AXUIElement(role: "AXRow", title: "OrigA", value: "", frame: RectDTO(x: 8, y: 80, width: 240, height: 32))
        rowB = AXUIElement(role: "AXRow", title: "TargetB", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
        rowC = AXUIElement(role: "AXRow", title: "ThirdC", value: "", frame: RectDTO(x: 8, y: 160, width: 240, height: 32))
        rowA.selected = useSelectionFlag
        rowB.selected = false
        rowC.selected = false
        sidebar.add(rowA); sidebar.add(rowB); sidebar.add(rowC)
        input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
        web.add(sidebar); web.add(input); win.add(web); app.windows = [win]

        func activate(_ name: String) {
            let prev = self.currentSession
            self.currentSession = name
            if self.useSelectionFlag {
                self.rowA.selected = (name == "OrigA")
                self.rowB.selected = (name == "TargetB")
                self.rowC.selected = (name == "ThirdC")
            }
            if self.useTitleUpdate {
                if useWebTitleOnly {
                    self.win.title = appTitle
                    self.web.title = name
                } else {
                    self.win.title = "\(name) - \(appTitle)"
                    self.web.title = "\(name) - \(appTitle)"
                }
            }
            // 按会话切换挂载当前输入框草稿/附件/是否存在输入框
            self.web.children = self.web.children.filter { $0 === self.sidebar || $0 === self.input }
            let wantInput = !(self.hideComposerOnB && name == "TargetB")
            if wantInput {
                if !self.web.children.contains(where: { $0 === self.input }) {
                    self.web.add(self.input)
                }
                self.input.value = self.draftsBySession[name] ?? ""
                self.input.children = []
                if let att = self.attachmentsBySession[name] {
                    self.input.add(att)
                }
            } else {
                self.web.children = self.web.children.filter { $0 !== self.input }
            }
            self.onSwitchEvent?(prev, name)
        }

        rowA.onPress = { [weak self] in
            guard let self else { return .failure }
            self.pressCounts["OrigA", default: 0] += 1
            if self.blockRestoreSwitch { return .failure }
            activate("OrigA")
            return .success
        }
        rowB.onPress = { [weak self] in
            guard let self else { return .failure }
            self.pressCounts["TargetB", default: 0] += 1
            activate("TargetB")
            return .success
        }
        rowC.onPress = { [weak self] in
            guard let self else { return .failure }
            self.pressCounts["ThirdC", default: 0] += 1
            activate("ThirdC")
            return .success
        }
    }

    func switchExternally(to name: String) {
        currentSession = name
        if useSelectionFlag {
            rowA.selected = (name == "OrigA")
            rowB.selected = (name == "TargetB")
            rowC.selected = (name == "ThirdC")
        }
        if useTitleUpdate {
            if web.title == "OrigA" || web.title == "TargetB" || web.title == "ThirdC" {
                web.title = name
            } else {
                win.title = "\(name) - Antigravity"
                web.title = "\(name) - Antigravity"
            }
        }
        input.value = draftsBySession[name] ?? ""
        input.children = []
        if let att = attachmentsBySession[name] {
            input.add(att)
        }
    }

    func attachHooks(route: InputRoute = .sky) {
        SimEnv.reset(app)
        configure(route, input)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        input.onSetValue = { [weak self] s in
            guard let self else { return }
            self.draftsBySession[self.currentSession] = (self.draftsBySession[self.currentSession] ?? "") + s
            self.input.value = self.draftsBySession[self.currentSession]
        }
        SimEnv.onPidChunk = { [weak self] ch in
            guard let self else { return }
            self.draftsBySession[self.currentSession] = (self.draftsBySession[self.currentSession] ?? "") + ch
            self.input.value = self.draftsBySession[self.currentSession]
        }
        SimEnv.onSkylightChunk = { [weak self] ch in
            guard let self else { return }
            self.draftsBySession[self.currentSession] = (self.draftsBySession[self.currentSession] ?? "") + ch
            self.input.value = self.draftsBySession[self.currentSession]
        }
        SimEnv.onReadValue = { [weak self] elem in
            guard let self, elem === self.input else { return nil }
            return self.draftsBySession[self.currentSession] ?? ""
        }
        SimEnv.onPidReturn = { [weak self] in
            guard let self else { return }
            let body = self.draftsBySession[self.currentSession] ?? ""
            self.submittedBySession.append((self.currentSession, body))
            self.draftsBySession[self.currentSession] = ""
            self.input.value = ""
        }
        SimEnv.onSkylightReturn = { [weak self] in
            guard let self else { return }
            let body = self.draftsBySession[self.currentSession] ?? ""
            self.submittedBySession.append((self.currentSession, body))
            self.draftsBySession[self.currentSession] = ""
            self.input.value = ""
        }
    }
}

private func runR15FixBgSwitchBasicAndGuardTests() {
    // 13a. 标题/WebArea 识别原会话（AXSelected 均 false，如 Electron/ChatGPT）后台临时切 B → 投递 → 自动切回 A 并核实恢复
    do {
        let rig = R15FixMultiSessionRig(appTitle: "ChatGPT", useSelectionFlag: false, useTitleUpdate: true, useWebTitleOnly: true)
        rig.attachHooks(route: .sky)
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "ChatGPT", sessionTitle: "TargetB",
            text: "webarea-title-restore-test", allowFlash: false, noSubmit: false
        )
        expect("r15fix_13a_bg_webarea_title_switch_deliver_and_restore_verified",
               !res.actionResult.ok && res.actionResult.detail == "submit_unconfirmed_skylight_cleared"
               && rig.currentSession == "OrigA" && rig.web.title == "OrigA"
               && rig.pressCounts["TargetB"] == 1 && rig.pressCounts["OrigA"] == 1
               && rig.submittedBySession.count == 1 && rig.submittedBySession[0].session == "TargetB"
               && rig.submittedBySession[0].text == "webarea-title-restore-test"
               && res.switchReport.sessionSwitched && res.switchReport.originalSessionRestored
               && res.switchReport.restoreVerified && res.switchReport.originalSessionLabel == "OrigA"
               && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.actionResult.detail ?? "") cur=\(rig.currentSession) report=\(res.switchReport)")
    }

    // 13b. 前台目标宿主在显式 --window TargetB --session TargetB 与 noSubmit 下均绝不自动切会话
    do {
        let rig = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rig.attachHooks(route: .sky)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
        let rFgExp = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "TargetB", sessionTitle: "TargetB",
            text: "fg-explicit-no-switch", allowFlash: false, noSubmit: false
        )
        let rFgNoSub = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "TargetB", sessionTitle: "TargetB",
            text: "fg-nosubmit-no-switch", allowFlash: false, noSubmit: true
        )
        expect("r15fix_13b_foreground_explicit_and_nosubmit_never_switch",
               rFgExp.actionResult.detail == "preflight_session_not_matched"
               && rFgExp.switchReport.switchDecision == "blocked_foreground"
               && rFgNoSub.actionResult.detail == "preflight_session_not_matched"
               && rFgNoSub.switchReport.switchDecision == "blocked_foreground"
               && rig.currentSession == "OrigA" && rig.rowA.selected && !rig.rowB.selected
               && SimEnv.pressCount == 0 && SimEnv.skyClickCount == 0 && rig.submittedBySession.isEmpty,
               "exp=\(rFgExp.actionResult.detail ?? "")/\(rFgExp.switchReport.switchDecision) ns=\(rFgNoSub.actionResult.detail ?? "")")
    }

    // 13c. 后台显式 --window TargetB --session TargetB：通过唯一侧栏消歧并临时切 B 投递后自动恢复 OrigA
    do {
        let rig = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rig.attachHooks(route: .sky)
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "TargetB", sessionTitle: "TargetB",
            text: "bg-explicit-window-disambig-deliver", allowFlash: false, noSubmit: false
        )
        expect("r15fix_13c_bg_explicit_session_window_disambiguates_switches_and_restores",
               res.actionResult.detail == "submit_unconfirmed_skylight_cleared"
               && rig.currentSession == "OrigA" && rig.rowA.selected && !rig.rowB.selected
               && rig.submittedBySession.count == 1 && rig.submittedBySession[0].session == "TargetB"
               && res.switchReport.sessionSwitched && res.switchReport.originalSessionRestored
               && res.switchReport.restoreVerified && res.switchReport.originalSessionLabel == "OrigA"
               && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.actionResult.detail ?? "") cur=\(rig.currentSession) report=\(res.switchReport)")
    }

    // 13d. ChatGPT 多窗（浮窗 Computer Use Controls + 主窗停在 OrigA）无 --window 时唯一定位主窗、临时切 B 投递并恢复 OrigA
    do {
        let rig = R15FixMultiSessionRig(appTitle: "ChatGPT", useSelectionFlag: false, useTitleUpdate: true, useWebTitleOnly: true)
        let floatWin = AXUIElement(role: "AXWindow", title: "Computer Use Controls", frame: RectDTO(x: 1180, y: 33, width: 332, height: 245))
        rig.app.windows = [floatWin, rig.win]
        rig.attachHooks(route: .sky)
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetB",
            text: "multiwindow-bg-switch-restore", allowFlash: false, noSubmit: false
        )
        expect("r15fix_13d_multiwindow_floating_panel_bg_switch_and_restore",
               res.actionResult.detail == "submit_unconfirmed_skylight_cleared"
               && rig.currentSession == "OrigA" && rig.web.title == "OrigA"
               && rig.submittedBySession.count == 1 && rig.submittedBySession[0].session == "TargetB"
               && res.switchReport.sessionSwitched && res.switchReport.originalSessionRestored && res.switchReport.restoreVerified
               && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.actionResult.detail ?? "") cur=\(rig.currentSession) report=\(res.switchReport)")
    }

    // 13e. 后台临时切换期间即使调用方传 allowFlash=true，也绝不降级到前台微闪/剪贴板；无后台通道时退避并恢复原会话 A
    do {
        let rig = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rig.attachHooks(route: .flash)
        let res = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB",
            text: "never-flash-after-bg-switch", allowFlash: true, noSubmit: false
        )
        expect("r15fix_13e_bg_temp_switch_forbids_flash_and_clipboard_and_restores_original",
               !res.actionResult.ok && res.actionResult.detail == "preflight_react_requires_active_window"
               && rig.currentSession == "OrigA" && rig.rowA.selected && !rig.rowB.selected
               && res.switchReport.sessionSwitched && res.switchReport.originalSessionRestored && res.switchReport.restoreVerified
               && SimEnv.focusCalls == 0 && SimEnv.pasteCount == 0
               && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0 && rig.submittedBySession.isEmpty,
               "detail=\(res.actionResult.detail ?? "") cur=\(rig.currentSession) focus=\(SimEnv.focusCalls) report=\(res.switchReport)")
    }

    // 13f. 原会话不可恢复全反例矩阵：首页未入侧栏 / 原会话同名歧义 / 多行同时选中 / 选中与标题矛盾 / 选中行空标题 / A 含草稿或附件 / 目标同名歧义
    do {
        // 1) 当前页 Home 不在侧栏
        let rigHome = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: false, useTitleUpdate: true)
        rigHome.win.title = "Home - Antigravity"; rigHome.web.title = "Home - Antigravity"
        rigHome.attachHooks(route: .sky)
        let rHome = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "x")

        // 2) 原会话同名歧义（两条 OrigA，其一选中）
        let rigDupOrig = R15FixMultiSessionRig(appTitle: "ZCode", useSelectionFlag: true, useTitleUpdate: false)
        let dupA = AXUIElement(role: "AXRow", title: "OrigA", value: "", frame: RectDTO(x: 8, y: 200, width: 240, height: 32))
        rigDupOrig.sidebar.add(dupA)
        rigDupOrig.attachHooks(route: .sky)
        let rDupOrig = AXTreeReader.backgroundSendDetailed(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "TargetB", text: "x")

        // 3) 多个侧栏行同时 selected=true
        let rigMultiSel = R15FixMultiSessionRig(appTitle: "ZCode", useSelectionFlag: true, useTitleUpdate: false)
        rigMultiSel.rowC.selected = true
        rigMultiSel.attachHooks(route: .sky)
        let rMultiSel = AXTreeReader.backgroundSendDetailed(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "TargetB", text: "x")

        // 4) 选中行 OrigA 与窗口标题 ThirdC 矛盾
        let rigConflict = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigConflict.win.title = "ThirdC - Antigravity"; rigConflict.web.title = "ThirdC - Antigravity"
        rigConflict.attachHooks(route: .sky)
        let rConflict = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "x")

        // 5) 选中行空标题
        let rigEmptyLbl = R15FixMultiSessionRig(appTitle: "ZCode", useSelectionFlag: true, useTitleUpdate: false)
        rigEmptyLbl.rowA.title = ""
        rigEmptyLbl.attachHooks(route: .sky)
        let rEmptyLbl = AXTreeReader.backgroundSendDetailed(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "TargetB", text: "x")

        // 6) 原会话 A 含纯空格草稿或附件
        let rigSpaceDraft = R15FixMultiSessionRig(appTitle: "ZCode", useSelectionFlag: true, useTitleUpdate: false)
        rigSpaceDraft.draftsBySession["OrigA"] = "   "
        rigSpaceDraft.input.value = "   "
        rigSpaceDraft.attachHooks(route: .sky)
        let rSpaceDraft = AXTreeReader.backgroundSendDetailed(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "TargetB", text: "x")

        let rigAttA = R15FixMultiSessionRig(appTitle: "ZCode", useSelectionFlag: true, useTitleUpdate: false)
        let chipA = AXUIElement(role: "AXImage", desc: "orig_attachment.png")
        rigAttA.input.add(chipA)
        rigAttA.attachHooks(route: .sky)
        let rAttA = AXTreeReader.backgroundSendDetailed(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "TargetB", text: "x")

        // 7) 目标会话 B 同名歧义
        let rigDupTarget = R15FixMultiSessionRig(appTitle: "ZCode", useSelectionFlag: true, useTitleUpdate: false)
        let dupB = AXUIElement(role: "AXRow", title: "TargetB", value: "", frame: RectDTO(x: 8, y: 200, width: 240, height: 32))
        rigDupTarget.sidebar.add(dupB)
        rigDupTarget.attachHooks(route: .sky)
        let rDupTarget = AXTreeReader.backgroundSendDetailed(appName: "ZCode", pid: 1, windowTitle: "ZCode", sessionTitle: "TargetB", text: "x")

        let allResults = [rHome, rDupOrig, rMultiSel, rConflict, rEmptyLbl, rSpaceDraft, rAttA, rDupTarget]
        let allBlocked = allResults.allSatisfy {
            !$0.actionResult.ok && $0.actionResult.detail == "preflight_session_not_matched" && !$0.switchReport.sessionSwitched
        }
        let zeroSideEffects = [rigHome, rigDupOrig, rigMultiSel, rigConflict, rigEmptyLbl, rigSpaceDraft, rigAttA, rigDupTarget].allSatisfy {
            $0.pressCounts["TargetB"] == 0 && $0.submittedBySession.isEmpty
        }
        expect("r15fix_13f_unrestorable_or_ambiguous_or_draft_in_a_never_switches",
               allBlocked && zeroSideEffects
               && rHome.switchReport.switchDecision.hasPrefix("blocked_original_unidentifiable:")
               && rDupOrig.switchReport.switchDecision.hasPrefix("blocked_original_ambiguous:")
               && rMultiSel.switchReport.switchDecision.hasPrefix("blocked_original_ambiguous:")
               && rConflict.switchReport.switchDecision.hasPrefix("blocked_original_ambiguous:")
               && rEmptyLbl.switchReport.switchDecision.hasPrefix("blocked_original_unidentifiable:")
               && rSpaceDraft.switchReport.switchDecision == "blocked_draft_or_attachment"
               && rAttA.switchReport.switchDecision == "blocked_draft_or_attachment"
               && rDupTarget.switchReport.switchDecision == "blocked_target_ambiguous",
               "decisions=\(allResults.map { $0.switchReport.switchDecision })")
    }
}

private func runR15FixMidflightTakeoverAndThirdSessionTests() {
    // 13g. 切到 B 后、写前复核（Checkpoint 2）：
    //   1) 用户把目标 App 切前台 -> deferred_busy，0 写，禁止把用户切回 A
    //   2) 用户主动切到第三会话 C -> preflight_session_not_matched，0 写，禁止把 C 抢回 A
    //   3) 目标 B 已有草稿 / 已有附件 -> preflight_draft_*，0 写，草稿/附件完好，安全止步不强切
    do {
        // 1) 切 B 后立刻转前台
        let rigFg = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigFg.attachHooks(route: .sky)
        rigFg.onSwitchEvent = { _, to in
            if to == "TargetB" {
                NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
            }
        }
        let rFg = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "hello")
        expect("r15fix_13g1_user_takes_foreground_after_switch_before_write_never_restores",
               rFg.actionResult.detail == "deferred_busy"
               && rigFg.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0
               && rigFg.currentSession == "TargetB" && rigFg.pressCounts["OrigA"] == 0
               && rFg.switchReport.sessionSwitched && !rFg.switchReport.originalSessionRestored
               && rFg.switchReport.restoreDetail == "restore_aborted_target_frontmost",
               "detail=\(rFg.actionResult.detail ?? "") cur=\(rigFg.currentSession) report=\(rFg.switchReport)")

        // 2a) 切 B 过程中用户同时选第三会话 C -> 立刻放弃 SkyLight 二次点击，绝不覆盖第三会话 C 或抢回 A
        let rigC1 = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigC1.attachHooks(route: .sky)
        rigC1.onSwitchEvent = { _, to in
            if to == "TargetB" {
                rigC1.switchExternally(to: "ThirdC")
            }
        }
        let rC1 = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "hello")
        expect("r15fix_13g2a_user_selects_third_session_c_during_switch_aborts_immediately",
               rC1.actionResult.detail == "preflight_session_not_matched"
               && rigC1.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0 && SimEnv.skyClickCount == 0
               && rigC1.currentSession == "ThirdC" && rigC1.rowC.selected && rigC1.pressCounts["OrigA"] == 0
               && !rC1.switchReport.sessionSwitched && !rC1.switchReport.originalSessionRestored
               && rC1.switchReport.switchDecision == "blocked_third_session_during_switch",
               "detail=\(rC1.actionResult.detail ?? "") cur=\(rigC1.currentSession) skyClick=\(SimEnv.skyClickCount) report=\(rC1.switchReport)")

        // 2b) 切到 B 成功后、写前准备阶段用户主动选第三会话 C -> Checkpoint 2 拦截（0 写），Checkpoint 3 绝不把 C 抢回 A
        let rigC2 = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigC2.attachHooks(route: .sky)
        var injectedCBeforeWrite = false
        SimEnv.onSleep = { delay in
            // 切到 B 后、在聚焦/写前预检（delay == 60_000）瞬间用户切到了第三会话 C
            if delay == 60_000 && rigC2.currentSession == "TargetB" && !injectedCBeforeWrite {
                injectedCBeforeWrite = true
                rigC2.switchExternally(to: "ThirdC")
            }
        }
        let rC2 = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "hello")
        expect("r15fix_13g2b_user_selects_third_session_c_after_switch_before_write_never_yanks_back_to_a",
               rC2.actionResult.detail == "preflight_session_not_matched"
               && injectedCBeforeWrite
               && rigC2.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0
               && rigC2.currentSession == "ThirdC" && rigC2.rowC.selected && rigC2.pressCounts["OrigA"] == 0
               && rC2.switchReport.sessionSwitched && !rC2.switchReport.originalSessionRestored
               && rC2.switchReport.restoreDetail == "restore_aborted_third_session_selected",
               "detail=\(rC2.actionResult.detail ?? "") injected=\(injectedCBeforeWrite) cur=\(rigC2.currentSession) report=\(rC2.switchReport)")

        // 3) 目标 B 本身含未发草稿：0 写入、完整保留 B 原有草稿，且在后台无用户接手前提下自动安全恢复回原会话 A
        let rigDraftB = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigDraftB.draftsBySession["TargetB"] = "用户留在B的草稿"
        rigDraftB.attachHooks(route: .sky)
        let rDraftB = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "hello")
        expect("r15fix_13g3_target_b_has_draft_zero_write_and_restores_orig_a",
               rDraftB.actionResult.detail == "preflight_draft_not_empty"
               && rigDraftB.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0
               && rigDraftB.draftsBySession["TargetB"] == "用户留在B的草稿"
               && rigDraftB.currentSession == "OrigA" && rigDraftB.rowA.selected
               && rDraftB.switchReport.originalSessionRestored && rDraftB.switchReport.restoreVerified,
               "detail=\(rDraftB.actionResult.detail ?? "") cur=\(rigDraftB.currentSession) draftB=\(rigDraftB.draftsBySession["TargetB"] ?? "") report=\(rDraftB.switchReport)")

        // 4) 目标 B 本身含附件：0 写入、完整保留 B 附件，且在后台无用户接手前提下自动安全恢复回原会话 A
        let rigAttB = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigAttB.attachmentsBySession["TargetB"] = AXUIElement(role: "AXImage", desc: "target_b_img.png")
        rigAttB.attachHooks(route: .sky)
        let rAttB = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "hello")
        expect("r15fix_13g4_target_b_has_attachment_zero_write_and_restores_orig_a",
               rAttB.actionResult.detail == "preflight_draft_has_attachments"
               && rigAttB.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0
               && rigAttB.attachmentsBySession["TargetB"] != nil
               && rigAttB.currentSession == "OrigA" && rigAttB.rowA.selected
               && rAttB.switchReport.originalSessionRestored && rAttB.switchReport.restoreVerified,
               "detail=\(rAttB.actionResult.detail ?? "") cur=\(rigAttB.currentSession) report=\(rAttB.switchReport)")
    }

    // 13h. 写入 B 途中（写中复核）：用户转前台 / 切至第三会话 C / 出现草稿覆盖 -> 立即中止、0 提交、0 盲删、绝不抢回 A
    do {
        let payload = "这是超过十六个字符的多块写入测试正文用于拦截中途用户接手"

        // 1) 写中用户切入前台
        let rigMidFg = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigMidFg.attachHooks(route: .sky)
        var midFgChunks = 0
        SimEnv.onSkylightChunk = { ch in
            midFgChunks += 1
            rigMidFg.draftsBySession[rigMidFg.currentSession] = (rigMidFg.draftsBySession[rigMidFg.currentSession] ?? "") + ch
            rigMidFg.input.value = rigMidFg.draftsBySession[rigMidFg.currentSession]
            if midFgChunks == 1 {
                NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
            }
        }
        let rMidFg = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: payload)
        expect("r15fix_13h1_midwrite_user_foreground_aborts_no_submit_no_restore",
               rMidFg.actionResult.detail == "write_unverified_user_input_detected"
               && rigMidFg.submittedBySession.isEmpty && SimEnv.pidDeleteCount == 0
               && rigMidFg.pressCounts["OrigA"] == 0 && rigMidFg.currentSession == "TargetB"
               && !rMidFg.switchReport.originalSessionRestored
               && rMidFg.switchReport.restoreDetail == "restore_aborted_target_frontmost",
               "detail=\(rMidFg.actionResult.detail ?? "") report=\(rMidFg.switchReport)")

        // 2) 写中用户选第三会话 C
        let rigMidC = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigMidC.attachHooks(route: .sky)
        var midCChunks = 0
        SimEnv.onSkylightChunk = { ch in
            midCChunks += 1
            rigMidC.draftsBySession[rigMidC.currentSession] = (rigMidC.draftsBySession[rigMidC.currentSession] ?? "") + ch
            rigMidC.input.value = rigMidC.draftsBySession[rigMidC.currentSession]
            if midCChunks == 1 {
                rigMidC.switchExternally(to: "ThirdC")
            }
        }
        let rMidC = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: payload)
        expect("r15fix_13h2_midwrite_third_session_c_aborts_no_submit_never_yanks_c",
               rMidC.actionResult.detail == "write_unverified_session_changed"
               && rigMidC.submittedBySession.isEmpty && SimEnv.pidDeleteCount == 0
               && rigMidC.currentSession == "ThirdC" && rigMidC.rowC.selected && rigMidC.pressCounts["OrigA"] == 0
               && !rMidC.switchReport.originalSessionRestored
               && rMidC.switchReport.restoreDetail == "restore_aborted_third_session_selected",
               "detail=\(rMidC.actionResult.detail ?? "") cur=\(rigMidC.currentSession) report=\(rMidC.switchReport)")
    }

    // 13i. 投递清空后、切回 A 前复核（Checkpoint 3）：
    //   1) 用户在切回 A 前转前台 -> 保留已提交证据，严禁抢回 A
    //   2) 用户在切回 A 前主动选第三会话 C -> 保留已提交证据，严禁把 C 抢回 A
    //   3) 用户在切回 A 前在 B 输入新草稿或挂附件 -> 保留已提交证据，严禁覆盖或切走 B
    //   4) 恢复按压 A 失败无法确认 -> 如实报 originalSessionRestored=false, restoreVerified=false
    // 第一次读空时被接管不能证明提交，第二次确认清空后被接管仍须保留证据。
    for takeoverRead in [1, 2] {
        let expectedSubmit = takeoverRead == 1 ? "submit_unconfirmed" : "submit_unconfirmed_skylight_cleared"
        // 1) 提交清空瞬间目标转前台
        let rigPostFg = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigPostFg.attachHooks(route: .sky)
        var clearedReadCount1 = 0
        SimEnv.onReadValue = { elem in
            guard elem === rigPostFg.input else { return nil }
            let val = rigPostFg.draftsBySession[rigPostFg.currentSession] ?? ""
            if val.isEmpty && !rigPostFg.submittedBySession.isEmpty {
                clearedReadCount1 += 1
                if clearedReadCount1 == takeoverRead {
                    NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
                }
            }
            return val
        }
        let rPostFg = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "post-fg-guard")
        expect("r15fix_13i1_pre_restore_foreground_takeover_aborts_restore_keeps_submit_proof_read\(takeoverRead)",
               rPostFg.actionResult.detail == expectedSubmit
               && rigPostFg.submittedBySession.count == 1
               && rigPostFg.pressCounts["OrigA"] == 0 && rigPostFg.currentSession == "TargetB"
               && rPostFg.switchReport.sessionSwitched && !rPostFg.switchReport.originalSessionRestored
               && !rPostFg.switchReport.restoreVerified
               && rPostFg.switchReport.restoreDetail == "restore_aborted_target_frontmost",
               "detail=\(rPostFg.actionResult.detail ?? "") cur=\(rigPostFg.currentSession) report=\(rPostFg.switchReport)")

        // 2) 提交清空瞬间用户选了第三会话 C
        let rigPostC = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigPostC.attachHooks(route: .sky)
        var clearedReadCount2 = 0
        SimEnv.onReadValue = { elem in
            guard elem === rigPostC.input else { return nil }
            let val = rigPostC.draftsBySession[rigPostC.currentSession] ?? ""
            if val.isEmpty && !rigPostC.submittedBySession.isEmpty {
                clearedReadCount2 += 1
                if clearedReadCount2 == takeoverRead {
                    rigPostC.switchExternally(to: "ThirdC")
                }
            }
            return val
        }
        let rPostC = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "post-c-guard")
        expect("r15fix_13i2_pre_restore_third_session_c_never_yanked_back_to_a_read\(takeoverRead)",
               rPostC.actionResult.detail == expectedSubmit
               && rigPostC.submittedBySession.count == 1
               && rigPostC.pressCounts["OrigA"] == 0 && rigPostC.currentSession == "ThirdC" && rigPostC.rowC.selected
               && rPostC.switchReport.sessionSwitched && !rPostC.switchReport.originalSessionRestored
               && rPostC.switchReport.restoreDetail == "restore_aborted_third_session_selected",
               "detail=\(rPostC.actionResult.detail ?? "") cur=\(rigPostC.currentSession) report=\(rPostC.switchReport)")

        // 3) 提交清空瞬间 B 出现新用户草稿
        let rigPostDraft = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigPostDraft.attachHooks(route: .sky)
        var clearedReadCount3 = 0
        SimEnv.onReadValue = { elem in
            guard elem === rigPostDraft.input else { return nil }
            let val = rigPostDraft.draftsBySession[rigPostDraft.currentSession] ?? ""
            if val.isEmpty && !rigPostDraft.submittedBySession.isEmpty {
                clearedReadCount3 += 1
                if clearedReadCount3 == takeoverRead {
                    // 清空确认返回后、下一次 restore 前复核立刻见到用户刚键入的新草稿
                    rigPostDraft.draftsBySession["TargetB"] = "用户刚打的新草稿"
                    rigPostDraft.input.value = "用户刚打的新草稿"
                    return ""
                }
            }
            return val
        }
        let rPostDraft = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "post-draft-guard")
        expect("r15fix_13i3_pre_restore_new_draft_in_b_aborts_restore_preserves_draft_read\(takeoverRead)",
               rPostDraft.actionResult.detail == expectedSubmit
               && rigPostDraft.submittedBySession.count == 1
               && rigPostDraft.pressCounts["OrigA"] == 0 && rigPostDraft.draftsBySession["TargetB"] == "用户刚打的新草稿"
               && rPostDraft.switchReport.sessionSwitched && !rPostDraft.switchReport.originalSessionRestored
               && rPostDraft.switchReport.restoreDetail == "restore_aborted_draft_or_attachment_present",
               "detail=\(rPostDraft.actionResult.detail ?? "") draft=\(rigPostDraft.draftsBySession["TargetB"] ?? "") report=\(rPostDraft.switchReport)")

    }
    do {
        // 4) 恢复切回 A 失败时如实报告未核实恢复，绝不谎报 restoreVerified=true
        let rigRestoreFail = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigRestoreFail.blockRestoreSwitch = true
        rigRestoreFail.attachHooks(route: .sky)
        let rRestoreFail = AXTreeReader.backgroundSendDetailed(appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB", text: "restore-fail-truthful")
        expect("r15fix_13i4_restore_failure_reported_truthfully_not_verified",
               rRestoreFail.actionResult.detail == "submit_unconfirmed_skylight_cleared"
               && rigRestoreFail.submittedBySession.count == 1
               && rRestoreFail.switchReport.sessionSwitched
               && !rRestoreFail.switchReport.originalSessionRestored
               && !rRestoreFail.switchReport.restoreVerified
               && rRestoreFail.switchReport.restoreDetail == "restore_switch_failed",
               "detail=\(rRestoreFail.actionResult.detail ?? "") report=\(rRestoreFail.switchReport)")
    }
}

private func runR15FixWindowDisambigAndLifecycleTests() {
    // 13j. 显式窗口 window_title_not_matched 严格区分「目标会话不在当前页」与「无效/歧义窗口」
    do {
        // 1) 目标会话滚出可见侧栏，但单多会话窗口含有效侧栏且 windowTitle 对应 sessionTitle -> preflight_session_not_matched（可等）
        let rigScrolledOut = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigScrolledOut.attachHooks(route: .sky)
        let rScrolled = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "ScrolledOutSession", sessionTitle: "ScrolledOutSession",
            text: "wait-for-scrolled-session", dryRun: true
        )

        // 2) 显式无关/无效窗口标题（即使目标会话在侧栏中！）-> window_title_not_matched（不可等）
        let rigInvalidWin = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigInvalidWin.attachHooks(route: .sky)
        let rInvalidWin = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "CompletelyInvalidWorkspaceXYZ", sessionTitle: "TargetB",
            text: "invalid-window", dryRun: false
        )

        // 3) 两个窗口的侧栏都包含 TargetB -> ambiguous_window_title（不可等）
        let rigAmb1 = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        let rigAmb2 = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigAmb1.app.windows = [rigAmb1.win, rigAmb2.win]
        rigAmb1.attachHooks(route: .sky)
        let rAmb = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "TargetB", sessionTitle: "TargetB",
            text: "ambiguous-two-windows", dryRun: false
        )

        expect("r15fix_13j_explicit_window_distinguishes_offpage_session_vs_invalid_vs_ambiguous",
               rScrolled.actionResult.detail == "preflight_session_not_matched"
               && rInvalidWin.actionResult.detail == "window_title_not_matched"
               && rigInvalidWin.pressCounts["TargetB"] == 0 && rigInvalidWin.submittedBySession.isEmpty
               && rAmb.actionResult.detail == "ambiguous_window_title"
               && rigAmb1.pressCounts["TargetB"] == 0 && rigAmb2.pressCounts["TargetB"] == 0,
               "scrolled=\(rScrolled.actionResult.detail ?? "") invalid=\(rInvalidWin.actionResult.detail ?? "") amb=\(rAmb.actionResult.detail ?? "")")
    }

    // 13k. 失败 / 超时 / 取消 / 异常路径下的自动恢复与安全止步对照
    do {
        // 1) 失败路径：切到 B 后发现 B 无输入框（no_composer_found）-> 0 写并自动恢复 OrigA 且核实恢复
        let rigNoComp = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigNoComp.hideComposerOnB = true
        rigNoComp.attachHooks(route: .sky)
        let rNoComp = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB",
            text: "no-composer-restore"
        )
        expect("r15fix_13k1_failure_no_composer_on_b_restores_original_a",
               rNoComp.actionResult.detail == "no_composer_found"
               && rigNoComp.currentSession == "OrigA" && rigNoComp.rowA.selected
               && rNoComp.switchReport.sessionSwitched && rNoComp.switchReport.originalSessionRestored
               && rNoComp.switchReport.restoreVerified,
               "detail=\(rNoComp.actionResult.detail ?? "") cur=\(rigNoComp.currentSession) report=\(rNoComp.switchReport)")

        // 2) 超时路径：切前已超时 -> 0 切；切到 B 后写前超时 -> 0 写并自动恢复 OrigA 且核实恢复
        let rigToPre = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigToPre.attachHooks(route: .sky)
        let rToPre = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB",
            text: "timeout-before-switch", deadline: Date().addingTimeInterval(-1.0)
        )
        let rigToMid = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigToMid.attachHooks(route: .sky)
        var dynDeadline = Date().addingTimeInterval(60.0)
        rigToMid.onSwitchEvent = { _, to in
            if to == "TargetB" {
                dynDeadline = Date().addingTimeInterval(-1.0)
            }
        }
        // 使用动态 shouldCancel/deadline：通过 deadline 在切完 B 后已过期模拟（直接用短时间偏移在 hook 中验证 cancel，再用已过期 deadline 验证 pre-switch）
        let rToMid = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB",
            text: "timeout-after-switch-before-write",
            shouldCancel: { Date() >= dynDeadline }
        )
        expect("r15fix_13k2_timeout_and_cancel_before_and_after_switch_restore_safely",
               rToPre.actionResult.detail == "preflight_timeout" && !rToPre.switchReport.sessionSwitched
               && rigToPre.pressCounts["TargetB"] == 0 && rigToPre.currentSession == "OrigA"
               && rToMid.actionResult.detail == "preflight_cancelled"
               && rigToMid.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0
               && rigToMid.currentSession == "OrigA" && rigToMid.rowA.selected
               && rToMid.switchReport.sessionSwitched && rToMid.switchReport.originalSessionRestored
               && rToMid.switchReport.restoreVerified,
               "pre=\(rToPre.actionResult.detail ?? "") mid=\(rToMid.actionResult.detail ?? "") curMid=\(rigToMid.currentSession) report=\(rToMid.switchReport)")

        // 3) 真正已到期 deadline 在切 B 后由 sleep 推进触发（切 B 后写前超时 -> 恢复 OrigA）
        let rigDeadlineAfterSwitch = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigDeadlineAfterSwitch.attachHooks(route: .sky)
        let deadlineTarget = Date().addingTimeInterval(0.06)
        rigDeadlineAfterSwitch.onSwitchEvent = { _, to in
            if to == "TargetB" {
                Thread.sleep(forTimeInterval: 0.08)
            }
        }
        let rDeadlineMid = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB",
            text: "real-deadline-after-switch", deadline: deadlineTarget
        )
        expect("r15fix_13k3_real_deadline_after_switch_before_write_restores_original_a",
               rDeadlineMid.actionResult.detail == "preflight_timeout"
               && rigDeadlineAfterSwitch.submittedBySession.isEmpty && SimEnv.skylightChunkCount == 0
               && rigDeadlineAfterSwitch.currentSession == "OrigA" && rigDeadlineAfterSwitch.rowA.selected
               && rDeadlineMid.switchReport.sessionSwitched && rDeadlineMid.switchReport.originalSessionRestored
               && rDeadlineMid.switchReport.restoreVerified,
               "detail=\(rDeadlineMid.actionResult.detail ?? "") cur=\(rigDeadlineAfterSwitch.currentSession) report=\(rDeadlineMid.switchReport)")

        // 4) 异常路径：切到 B 后原会话 A 行从侧栏消失（被归档/删除）-> 安全止步 restore_aborted_original_row_unavailable，不崩溃不误切 C
        let rigOrigGone = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigOrigGone.attachHooks(route: .sky)
        rigOrigGone.onSwitchEvent = { _, to in
            if to == "TargetB" {
                rigOrigGone.sidebar.children = rigOrigGone.sidebar.children.filter { $0 !== rigOrigGone.rowA }
            }
        }
        let rOrigGone = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "TargetB",
            text: "orig-disappeared-anomaly"
        )
        expect("r15fix_13k4_anomaly_original_row_vanished_aborts_restore_safely",
               rOrigGone.actionResult.detail == "submit_unconfirmed_skylight_cleared"
               && rigOrigGone.submittedBySession.count == 1
               && rigOrigGone.pressCounts["ThirdC"] == 0
               && rOrigGone.switchReport.sessionSwitched && !rOrigGone.switchReport.originalSessionRestored
               && rOrigGone.switchReport.restoreDetail == "restore_aborted_original_row_unavailable",
               "detail=\(rOrigGone.actionResult.detail ?? "") report=\(rOrigGone.switchReport)")

        // 5) 保留用户主动 jump：主动切到 TargetB 并留在 TargetB（不恢复 OrigA）
        let rigJump = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
        rigJump.attachHooks(route: .sky)
        let rJump = AXTreeReader.jumpToRunningAppSession(appName: "Antigravity", pid: 1, sessionTitle: "TargetB")
        expect("r15fix_13k5_user_explicit_jump_still_switches_and_stays_on_target",
               rJump.ok && rJump.detail == "ax_pressed_sidebar_session"
               && rigJump.currentSession == "TargetB" && rigJump.rowB.selected && !rigJump.rowA.selected
               && rigJump.pressCounts["TargetB"] == 1 && rigJump.pressCounts["OrigA"] == 0,
               "ok=\(rJump.ok) detail=\(rJump.detail ?? "") cur=\(rigJump.currentSession)")
    }
}

private func runR15FixConcurrencySerializationTest() {
    // 13l. 并发多单防互相切串：两个并发线程对同一 PID 分别投递 SessionB1 与 SessionB2（原会话 OrigA）。
    //      第 1 单写中通过信号量释放第 2 单并保持 50ms 占用，验证按 PID 串行锁彻底杜绝交叉切串：
    //      两单均以 OrigA 为原会话、各自精准送达 B1/B2 恰好一次、OrigA 零写、终态核实回到 OrigA。
    let app = AXUIElement(role: "AXApplication")
    let win = AXUIElement(role: "AXWindow", title: "OrigA - Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
    let web = AXUIElement(role: "AXWebArea", title: "OrigA - Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
    let sb = AXUIElement(role: "AXGroup", frame: RectDTO(x: 0, y: 40, width: 260, height: 760))
    sb.subrole = "AXLandmarkNavigation"
    let rA = AXUIElement(role: "AXRow", title: "OrigA", value: "", frame: RectDTO(x: 8, y: 80, width: 240, height: 32))
    let rB1 = AXUIElement(role: "AXRow", title: "SessionB1", value: "", frame: RectDTO(x: 8, y: 120, width: 240, height: 32))
    let rB2 = AXUIElement(role: "AXRow", title: "SessionB2", value: "", frame: RectDTO(x: 8, y: 160, width: 240, height: 32))
    rA.selected = true
    sb.add(rA); sb.add(rB1); sb.add(rB2)
    let input = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
    web.add(sb); web.add(input); win.add(web); app.windows = [win]

    let stateLock = NSLock()
    var curSess = "OrigA"
    var drafts: [String: String] = ["OrigA": "", "SessionB1": "", "SessionB2": ""]
    var submitted: [(String, String)] = []
    var timeline: [String] = []
    let midWriteSem = DispatchSemaphore(value: 0)
    var signaledOrder2 = false

    func selectSession(_ s: String) {
        stateLock.lock()
        curSess = s
        rA.selected = (s == "OrigA")
        rB1.selected = (s == "SessionB1")
        rB2.selected = (s == "SessionB2")
        win.title = "\(s) - Antigravity"
        web.title = "\(s) - Antigravity"
        input.value = drafts[s] ?? ""
        timeline.append("switch:\(s)")
        stateLock.unlock()
    }
    rA.onPress = { selectSession("OrigA"); return .success }
    rB1.onPress = { selectSession("SessionB1"); return .success }
    rB2.onPress = { selectSession("SessionB2"); return .success }

    SimEnv.reset(app)
    configure(.sky, input)
    NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
    SimEnv.onSkylightChunk = { ch in
        var shouldWait = false
        stateLock.lock()
        drafts[curSess] = (drafts[curSess] ?? "") + ch
        input.value = drafts[curSess]
        if curSess == "SessionB1" && !signaledOrder2 {
            signaledOrder2 = true
            shouldWait = true
        }
        stateLock.unlock()
        if shouldWait {
            midWriteSem.signal()
            Thread.sleep(forTimeInterval: 0.05)
        }
    }
    SimEnv.onReadValue = { elem in
        guard elem === input else { return nil }
        stateLock.lock()
        let v = drafts[curSess] ?? ""
        stateLock.unlock()
        return v
    }
    SimEnv.onSkylightReturn = {
        stateLock.lock()
        let body = drafts[curSess] ?? ""
        submitted.append((curSess, body))
        timeline.append("submit:\(curSess)")
        drafts[curSess] = ""
        input.value = ""
        stateLock.unlock()
    }

    var res1: AXTreeReader.BackgroundSendDetailedResult? = nil
    var res2: AXTreeReader.BackgroundSendDetailedResult? = nil
    let grp = DispatchGroup()
    grp.enter()
    DispatchQueue.global(qos: .userInitiated).async {
        res1 = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "SessionB1",
            text: "order-one-payload-for-b1", allowFlash: false, noSubmit: false
        )
        grp.leave()
    }
    grp.enter()
    DispatchQueue.global(qos: .userInitiated).async {
        _ = midWriteSem.wait(timeout: .now() + 3.0)
        res2 = AXTreeReader.backgroundSendDetailed(
            appName: "Antigravity", pid: 1, windowTitle: "Antigravity", sessionTitle: "SessionB2",
            text: "order-two-payload-for-b2", allowFlash: false, noSubmit: false
        )
        grp.leave()
    }
    grp.wait()

    let expectedTimeline = [
        "switch:SessionB1", "submit:SessionB1", "switch:OrigA",
        "switch:SessionB2", "submit:SessionB2", "switch:OrigA",
    ]
    let ok1 = res1?.actionResult.detail == "submit_unconfirmed_skylight_cleared"
        && res1?.switchReport.originalSessionLabel == "OrigA"
        && res1?.switchReport.originalSessionRestored == true
        && res1?.switchReport.restoreVerified == true
    let ok2 = res2?.actionResult.detail == "submit_unconfirmed_skylight_cleared"
        && res2?.switchReport.originalSessionLabel == "OrigA"
        && res2?.switchReport.originalSessionRestored == true
        && res2?.switchReport.restoreVerified == true
    let b1Msgs = submitted.filter { $0.0 == "SessionB1" }.map { $0.1 }
    let b2Msgs = submitted.filter { $0.0 == "SessionB2" }.map { $0.1 }
    let origMsgs = submitted.filter { $0.0 == "OrigA" }
    expect("r15fix_13l_concurrent_two_orders_serialized_zero_cross_switch",
           ok1 && ok2 && timeline == expectedTimeline
           && b1Msgs == ["order-one-payload-for-b1"]
           && b2Msgs == ["order-two-payload-for-b2"]
           && origMsgs.isEmpty && curSess == "OrigA" && rA.selected && !rB1.selected && !rB2.selected
           && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
           "ok1=\(ok1) ok2=\(ok2) timeline=\(timeline) submitted=\(submitted) cur=\(curSess)")
}

runR15FixBgSwitchBasicAndGuardTests()
runR15FixMidflightTakeoverAndThirdSessionTests()
runR15FixWindowDisambigAndLifecycleTests()
runR15FixConcurrencySerializationTest()

// =========================================================================
// R15fix 第 1 路补充原生决策用例（ChatGPT ProseMirror 1007 字、127/128/129 边界与防改稿）
// =========================================================================
do {
    let fixture1007 =
        "A01 甲乙丙丁戊己庚辛壬癸子 2 丑寅卯辰巳 abcd（午未申，efghijk_lmnopqrst_uvwx=yza_bcdefghij），" +
        "酉戌亥春夏秋冬东西南 Bklmnop 北风霜。\n" +
        "\n" +
        "1. 雨雪：/Cqrst/u/vwxy/zabcdefg/hij/klmno-pqrstuv（wxyz@3a4b56c，山川 defghi/jklm@n78opq9 河 01 海星，辰日月甲乙）\n" +
        "   - 2rs3456：DEF 丙丁戊己庚辛壬癸子 + 丑寅卯辰巳午未 tuvwxyz_abc_defgh_ijklmnopqr\n" +
        "   - 78s90t1：申酉戌亥春 uvwxyza_bcdefg 夏秋冬东 + GHI 西南北风霜雨 hij/klm/nop（雪山 23 川河海星辰）\n" +
        "   - 4567890：日月甲乙丙/丁戊己庚辛壬 qrstuvw_xyzabc\n" +
        "   - d1e2f34：JKL 癸子丑寅卯辰 Mgh 巳午未申酉戌亥春夏秋（56 冬东西南）\n" +
        "   - 7i8j90k：NOPQRS 北 lmno/pqrstuv-w1x.yz 风霜雨雪\n" +
        "2. 山川：河海 23 星 T4U 56/78 VWXY；辰日月甲乙丙丁戊己庚辛 ZabcdAefghij.klm（Bnopq Crst Duvwxyz，" +
        "EFG-901 abc2345d...，HIJ 67890，壬癸子丑，efghij.klmn KLM-123 寅卯）；辰 NOPQRS 巳午 opqrstu/vwx_y4z.ab " +
        "未 567/890 TUVW（Xcdefg 123/456、申酉戌亥 789/012、Yhijk 春夏 34/56，7 秋冬 8 东西）。\n" +
        "3. 南北风霜雨：lmnopqrst/uvw/xyzabcd-9e0f123/g45-hij/klmno-pqrst/uvwx-yzab/c67/ 雪山 defghi.jk、" +
        "lmn-opqr.st/uvwx（川河海星辰日）、yzabcd-efghi.jklm（Z89 月甲乙丙丁戊 nopqrstu_vwxyza）、" +
        "bcdefghi-jklmnopq.rstu、vwxyzabcdefg.hijk、lmnopq-rstuvwx.yzab。\n" +
        "4. 己庚：辛壬癸 ABC 子丑寅卯辰巳午/DEF 未申酉戌亥春夏秋冬东西南北风霜；c01234d5 雨雪山川河海星辰日月甲乙丙丁戊 efgh 6789。"

    func makeChatGPTProseMirrorRig() -> (AXUIElement, AXUIElement, AXUIElement, AXUIElement) {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "ChatGPT", frame: RectDTO(x: 0, y: 0, width: 1470, height: 825))
        let web = AXUIElement(role: "AXWebArea", title: "TargetCodexSession", frame: RectDTO(x: 0, y: 0, width: 1470, height: 825))
        let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 500, y: 740, width: 700, height: 40))
        ta.domClasses = ["ProseMirror"]
        ta.domIdentifier = "prompt-textarea"
        web.add(ta); win.add(web); app.windows = [win]
        return (app, win, web, ta)
    }

    // R15fix-1: ChatGPT ProseMirror 1007 字长文（\n\n->\n 空段折叠 + 尾 <br> 换行 + 行首空格 NBSP + 零宽锚点 + 1 块滞后）完整提交
    do {
        let (app, _, _, ta) = makeChatGPTProseMirrorRig()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var steps: [String] = []
        var submitted: [String] = []
        var cleared = false

        func transform(_ raw: String) -> String {
            var s = raw
            while s.contains("\n\n") { s = s.replacingOccurrences(of: "\n\n", with: "\n") }
            s = s.components(separatedBy: "\n").map { line -> String in
                var cs = Array(line)
                var i = 0
                while i < cs.count && cs[i] == " " { cs[i] = "\u{00A0}"; i += 1 }
                return String(cs)
            }.joined(separator: "\n")
            if !s.isEmpty { s = "\u{200B}" + s + "\n" }
            return s
        }

        SimEnv.onSkylightChunk = { steps.append($0) }
        SimEnv.onSkylightShiftReturn = { steps.append("\n") }
        SimEnv.onSkylightReturn = { submitted.append(steps.joined()); steps.removeAll(); cleared = true }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            if cleared { return "" }
            let raw = steps.count >= 76 ? steps.joined() : steps.dropLast().joined()
            return transform(raw)
        }

        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetCodexSession",
            text: fixture1007, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("r15fix_chatgpt_prosemirror_1007_full_delivery",
               !res.ok && res.detail == "submit_unconfirmed_skylight_cleared"
               && submitted == [fixture1007]
               && SimEnv.skylightShiftReturnCount == 10
               && SimEnv.skylightReturnCount == 1
               && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.detail ?? "") subCount=\(submitted.count) subLen=\(submitted.first?.count ?? -1) shiftRet=\(SimEnv.skylightShiftReturnCount)")
    }

    // R15fix-2: 127 / 128 / 129 字符边界 + 段落树子节点重建（顶层 AXValue="\n"，子节点含空段落 <p><br></p>）
    for len in [127, 128, 129] {
        let sample = String(fixture1007.prefix(len))
        let (app, _, _, ta) = makeChatGPTProseMirrorRig()
        ta.value = "\n"
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var rawBuf = ""
        var submitted: [String] = []
        func syncParagraphTree() {
            ta.children.removeAll()
            if rawBuf.isEmpty { return }
            for para in rawBuf.components(separatedBy: "\n") {
                let grp = AXUIElement(role: "AXGroup")
                if para.isEmpty {
                    grp.add(AXUIElement(role: "AXStaticText", value: "\n"))
                } else {
                    grp.add(AXUIElement(role: "AXStaticText", value: para))
                }
                ta.add(grp)
            }
        }
        SimEnv.onSkylightChunk = { rawBuf += $0; syncParagraphTree() }
        SimEnv.onSkylightShiftReturn = { rawBuf += "\n"; syncParagraphTree() }
        SimEnv.onSkylightReturn = { submitted.append(rawBuf); rawBuf = ""; syncParagraphTree() }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetCodexSession",
            text: sample, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("r15fix_chatgpt_paragraph_tree_boundary_\(len)",
               !res.ok && res.detail == "submit_unconfirmed_skylight_cleared"
               && submitted == [sample] && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
               "len=\(len) detail=\(res.detail ?? "") subLen=\(submitted.first?.count ?? -1)")
    }

    // R15fix-3: 富文本下真实用户改稿与真实覆盖仍严格拦截（0 提交、0 盲删、完整保留用户草稿）
    do {
        let (app, _, _, ta) = makeChatGPTProseMirrorRig()
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var delCount = 0
        SimEnv.onSkylightChunk = { chunk in
            buf += chunk
            if buf.count >= 32 && !buf.contains("用户插话") {
                buf += "用户插话"
            }
        }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onDelete = { delCount += 1 }
        SimEnv.onReadValue = { elem in elem === ta ? buf : nil }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetCodexSession",
            text: fixture1007, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("r15fix_chatgpt_richtext_real_user_edit_still_aborts_cleanly",
               !res.ok && res.detail == "chunk_overwrite_detected"
               && buf.contains("用户插话") && SimEnv.skylightReturnCount == 0 && delCount == 0 && SimEnv.focusCalls == 0,
               "detail=\(res.detail ?? "") ret=\(SimEnv.skylightReturnCount) del=\(delCount)")
    }
}

// =========================================================================
// R16-live 第 1 路：三层富文本授权（写中前缀 / 真实提交 / noSubmit 清理）全正反例防回退
// =========================================================================
private func runR16RichTextAuthorizationTests() {
    let iso1007 =
        "合成脱敏基线回执：本轮并行回归已完成，核心产物已落盘，状态为 synthetic_ok，版本基线 main@0000000，构建号 build-1501，共 26 项通过。验证结束测试测。\n" +
        "\n" +
        "1. 脱敏产物路径：sandbox/r15fix/reports/summary_v1.md 与 sandbox/r15fix/logs/trace_01.json，用于核对前 128 字符边。\n" +
        "验证项 A：单向长文多段空行回读收敛与原文哈希一致性，校验指标 pass_rate=100%，状态码 status=ok。测测测测\n" +
        "验证项 B：相对路径 fixtures/demo_case/sub_04.json 与模块 synapse/adapters.py 核验无截断残留。验验\n" +
        "基线快照：archive/baseline/commit_0000000.tar\n" +
        "聚焦与剪贴板不变量：零焦点切换、零剪贴板读写、零草稿触碰，全程静默后台执行完成。完完完完完完完\n" +
        "样例索引：cases/rich_text/boundary_128_check.txt000\n" +
        "2. 富文本编辑器分段与回读滞后对照：在 ProseMirror/Lexical 同构窗口中验证 127/128/129 字符边界、空段落双换行、异步回显延迟与真实覆写拦截，路径 artifacts/richtext/suite_08.json，标识 id=rt_check_08_alpha_beta_gamma，核对 sha256_prefix=0123456789abcdef，确认 chunk_overwrite_detected 与正常多段换行严格区分，不误标待\n" +
        "3. 前台禁切与后台可恢复临时切换对照：前台目标宿主严格进入 waiting_target 且零切会话；后台唯一可信且可恢复时临时切至目标会话投递并自动恢复原会话，每步前复核焦点/草稿/附件/第三会话，路径 artifacts/session/switch_09.json，key=sess_sw_09_verify_restore_ok。核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核\n" +
        "4. 取消超时与强杀防重发：校验 artifacts/crash/recover_10.json，确认重启只读复核且宿主实收严格为 1，绝不盲重发。证证证"

    func makeWebRig(proseMirror: Bool) -> (AXUIElement, AXUIElement, AXUIElement, AXUIElement) {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "ChatGPT", frame: RectDTO(x: 0, y: 0, width: 1470, height: 825))
        let web = AXUIElement(role: "AXWebArea", title: "TargetSession", frame: RectDTO(x: 0, y: 0, width: 1470, height: 825))
        let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 500, y: 740, width: 700, height: 40))
        if proseMirror {
            ta.domClasses = ["ProseMirror"]
            ta.domIdentifier = "prompt-textarea"
        }
        web.add(ta); win.add(web); app.windows = [win]
        return (app, win, web, ta)
    }

    // 反例 1a：预期 A\n\nB，写中曾展开 A\n\n 随后用户删空行变 A\nB -> 必须拦截、0 提交、0 删除
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var submitted: [String] = []
        SimEnv.onSkylightChunk = { ch in
            buf += ch
            if buf == "A\n\nB" {
                // 此前 step 3 已完整回显 A\n\n（空段展开），用户随后删掉空行
                buf = "A\nB"
            }
        }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onSkylightReturn = { submitted.append(buf); buf = "" }
        SimEnv.onReadValue = { elem in elem === ta ? buf : nil }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\n\nB", allowFlash: false, noSubmit: false
        )
        expect("r16_neg1a_expanded_then_deleted_blank_line_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch"
               && submitted.isEmpty && SimEnv.skylightReturnCount == 0
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0 && buf == "A\nB",
               "detail=\(res.detail ?? "") sub=\(submitted) buf=\(buf.debugDescription)")
    }

    // 反例 1b：段落树曾达 3 段（含空段 <p><br></p>），随后被删成 2 段 A\nB -> 必须拦截、0 提交、0 删除
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        ta.value = "\n"
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var rawBuf = ""
        var submitted: [String] = []
        func syncTree(_ text: String) {
            ta.children.removeAll()
            if text.isEmpty { return }
            for para in text.components(separatedBy: "\n") {
                let grp = AXUIElement(role: "AXGroup")
                grp.add(AXUIElement(role: "AXStaticText", value: para.isEmpty ? "\n" : para))
                ta.add(grp)
            }
        }
        SimEnv.onSkylightChunk = { ch in
            rawBuf += ch
            if rawBuf == "第一段正文内容超过十六个字\n\n第二段正文测试" {
                rawBuf = "第一段正文内容超过十六个字\n第二段正文测试"
            }
            syncTree(rawBuf)
        }
        SimEnv.onSkylightShiftReturn = { rawBuf += "\n"; syncTree(rawBuf) }
        SimEnv.onSkylightReturn = { submitted.append(rawBuf); rawBuf = ""; syncTree("") }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "第一段正文内容超过十六个字\n\n第二段正文测试", allowFlash: false, noSubmit: false
        )
        expect("r16_neg1b_paragraph_tree_expanded_then_deleted_blank_line_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch"
               && submitted.isEmpty && SimEnv.skylightReturnCount == 0
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0,
               "detail=\(res.detail ?? "") sub=\(submitted)")
    }

    // 反例 1c：AXWebArea 下 top_value_direct / AXSetValue 直写 A\n\nB 后实际读回 A\nB（无写中折叠证据）-> 拦截、0 提交
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: false)
        SimEnv.reset(app)
        configure(.ax, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var submitted: [String] = []
        ta.onSetValue = { _ in ta.value = "A\nB" }
        SimEnv.onPidReturn = { submitted.append(ta.value ?? ""); ta.value = "" }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\n\nB", allowFlash: false, noSubmit: false
        )
        expect("r16_neg1c_direct_ax_write_blank_line_lost_no_evidence_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch"
               && submitted.isEmpty && SimEnv.pidReturnCount == 0
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0 && ta.value == "A\nB",
               "detail=\(res.detail ?? "") sub=\(submitted) val=\(ta.value ?? "")")
    }

    // 反例 1d：写后收敛为 A\n\nB，发键 Return 前瞬间用户删空行变 A\nB -> 零漂移锁拦截、0 提交
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var submitted: [String] = []
        var mutatedAfterSettle = false
        SimEnv.onSkylightChunk = { buf += $0 }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onSkylightReturn = { submitted.append(buf); buf = "" }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            if buf == "A\n\nB" && !mutatedAfterSettle {
                mutatedAfterSettle = true
                let snap = buf
                buf = "A\nB"
                return snap
            }
            return buf
        }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\n\nB", allowFlash: false, noSubmit: false
        )
        expect("r16_neg1d_post_settle_before_return_delete_blank_line_zero_drift_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch" && mutatedAfterSettle
               && submitted.isEmpty && SimEnv.skylightReturnCount == 0 && buf == "A\nB",
               "detail=\(res.detail ?? "") sub=\(submitted) buf=\(buf.debugDescription)")
    }

    // 反例 1e：ProseMirror 写中持续折叠并收敛锁住 settledRawSnapshot 后，发键前发生 1 字节漂移 -> 零漂移锁拦截、0 提交
    do {
        let payload = "第一段用于触发写中持续折叠的长前缀文本\n\n第二段用于确认写中持续折叠证据的正文内容"
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var submitted: [String] = []
        var fullCollapsedReads = 0
        var drifted = false
        SimEnv.onSkylightChunk = { buf += $0 }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onSkylightReturn = { submitted.append(buf); buf = "" }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            if buf.isEmpty { return "" }
            var shown = buf.replacingOccurrences(of: "\n\n", with: "\n")
            if buf == payload {
                fullCollapsedReads += 1
                if fullCollapsedReads == 2 {
                    drifted = true
                    shown += "!"
                }
            }
            return "\u{200B}" + shown + "\n"
        }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: payload, allowFlash: false, noSubmit: false
        )
        expect("r16_neg1e_collapsed_settled_snapshot_1byte_drift_before_return_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch" && drifted
               && submitted.isEmpty && SimEnv.skylightReturnCount == 0 && SimEnv.pidDeleteCount == 0,
               "detail=\(res.detail ?? "") drifted=\(drifted) ret=\(SimEnv.skylightReturnCount)")
    }

    // 反例 2：预期 A\nB，实际多添空行变成 A\n\nB（写中与终态均拦截，0 提交、0 删除）
    do {
        let (app1, _, _, ta1) = makeWebRig(proseMirror: true)
        SimEnv.reset(app1)
        configure(.sky, ta1)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf1 = ""
        var sub1: [String] = []
        SimEnv.onSkylightChunk = { buf1 += $0 }
        SimEnv.onSkylightShiftReturn = { buf1 += "\n\n" }
        SimEnv.onSkylightReturn = { sub1.append(buf1); buf1 = "" }
        SimEnv.onReadValue = { elem in elem === ta1 ? buf1 : nil }
        let r1 = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\nB", allowFlash: false, noSubmit: false
        )

        let (app2, _, _, ta2) = makeWebRig(proseMirror: false)
        SimEnv.reset(app2)
        configure(.ax, ta2)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var sub2: [String] = []
        ta2.onSetValue = { _ in ta2.value = "A\n\nB" }
        SimEnv.onPidReturn = { sub2.append(ta2.value ?? ""); ta2.value = "" }
        let r2 = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\nB", allowFlash: false, noSubmit: false
        )
        expect("r16_neg2_extra_blank_line_blocked_midwrite_and_submit",
               !r1.ok && r1.detail == "chunk_overwrite_detected" && sub1.isEmpty && SimEnv.skylightReturnCount == 0
               && !r2.ok && r2.detail == "text_truncated_or_mismatch" && sub2.isEmpty && SimEnv.pidReturnCount == 0,
               "r1=\(r1.detail ?? "") r2=\(r2.detail ?? "")")
    }

    // 反例 3：正文中间新增 U+200B / U+FEFF / U+2060（含行内及内部换行相邻）-> 全部拦截、0 提交、0 删除
    for (tag, expText, mutatedText) in [
        ("inline_200b", "AB", "A\u{200B}B"),
        ("inline_feff", "AB", "A\u{FEFF}B"),
        ("inline_2060", "AB", "A\u{2060}B"),
        ("mid_nl_before_200b", "A\nB", "A\u{200B}\nB"),
        ("mid_nl_after_feff", "A\nB", "A\n\u{FEFF}B"),
    ] {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var submitted: [String] = []
        SimEnv.onSkylightChunk = { ch in
            buf += ch
            if buf == expText { buf = mutatedText }
        }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onSkylightReturn = { submitted.append(buf); buf = "" }
        SimEnv.onReadValue = { elem in elem === ta ? buf : nil }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: expText, allowFlash: false, noSubmit: false
        )
        expect("r16_neg3_inline_zero_width_\(tag)_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch"
               && submitted.isEmpty && SimEnv.skylightReturnCount == 0
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0,
               "tag=\(tag) detail=\(res.detail ?? "") sub=\(submitted)")
    }

    // 反例 4：预期末尾 1-2 个换行消失（A\n -> A、A\n\n -> A、A\n\n -> A\n）-> 全部拦截、0 提交
    for (tag, expText, observedText) in [
        ("drop_single_tail_nl", "A\n", "A"),
        ("drop_double_tail_nl", "A\n\n", "A"),
        ("drop_one_of_double_tail_nl", "A\n\n", "A\n"),
    ] {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var written = ""
        var submitted: [String] = []
        SimEnv.onSkylightChunk = { written += $0 }
        SimEnv.onSkylightShiftReturn = { written += "\n" }
        SimEnv.onSkylightReturn = { submitted.append(observedText); written = "" }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            return written == expText ? observedText : written
        }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: expText, allowFlash: false, noSubmit: false
        )
        expect("r16_neg4_trailing_newline_\(tag)_blocked",
               !res.ok && res.detail == "text_truncated_or_mismatch"
               && submitted.isEmpty && SimEnv.skylightReturnCount == 0
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0,
               "tag=\(tag) detail=\(res.detail ?? "") ret=\(SimEnv.skylightReturnCount)")
    }

    // 反例 5：noSubmit 下 AXWebArea 内用户删/加空行或插零宽字符 + ProseMirror 空段折叠 -> 必须返回 cleanup_aborted_content_changed，0 Cmd+A、0 Delete
    for (tag, expText, mutatedText) in [
        ("delete_blank_line", "A\n\nB", "A\nB"),
        ("add_blank_line", "A\nB", "A\n\nB"),
        ("insert_200b", "AB", "A\u{200B}B"),
        ("insert_feff", "AB", "A\u{FEFF}B"),
        ("insert_2060", "AB", "A\u{2060}B"),
    ] {
        let (app, _, _, ta) = makeWebRig(proseMirror: false)
        SimEnv.reset(app)
        configure(.ax, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        ta.onSetValue = { _ in buf = mutatedText; ta.value = mutatedText }
        SimEnv.onReadValue = { elem in elem === ta ? buf : nil }
        SimEnv.onDelete = { buf = ""; ta.value = "" }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: expText, allowFlash: false, noSubmit: true
        )
        expect("r16_neg5a_nosubmit_webarea_\(tag)_aborts_zero_select_zero_delete",
               !res.ok && res.detail == "cleanup_aborted_content_changed"
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0
               && SimEnv.skylightReturnCount == 0 && SimEnv.pidReturnCount == 0
               && buf == mutatedText,
               "tag=\(tag) detail=\(res.detail ?? "") sel=\(SimEnv.selectCount) del=\(SimEnv.pidDeleteCount) buf=\(buf.debugDescription)")
    }

    // 反例 5b：noSubmit 下即便是 ProseMirror 写中发生空段折叠（A\n\nB -> A\nB），层 3 绝不用宽松等价放行 Cmd+A + Delete
    do {
        let payload = "第一段用于验证清理禁止折叠的前缀文本\n\n第二段正文内容"
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        SimEnv.onSkylightChunk = { buf += $0 }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onDelete = { buf = "" }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            return buf.replacingOccurrences(of: "\n\n", with: "\n")
        }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: payload, allowFlash: false, noSubmit: true
        )
        expect("r16_neg5b_nosubmit_prosemirror_collapse_forbids_select_delete",
               !res.ok && res.detail == "cleanup_aborted_content_changed"
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0 && buf == payload,
               "detail=\(res.detail ?? "") sel=\(SimEnv.selectCount) del=\(SimEnv.pidDeleteCount)")
    }

    // 反例 5c：noSubmit 收敛后、发 Cmd+A 前用户删掉尾双换行（A\n\n -> A）-> 零漂移锁拦截 cleanup_aborted_content_changed，0 Cmd+A、0 Delete
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: false)
        SimEnv.reset(app)
        configure(.ax, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var reads = 0
        ta.onSetValue = { buf = $0; ta.value = $0 }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            if buf.isEmpty { return "" }
            reads += 1
            if reads == 1 { return buf }
            buf = "A"
            return buf
        }
        SimEnv.onDelete = { buf = "" }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\n\n", allowFlash: false, noSubmit: true
        )
        expect("r16_neg5c_nosubmit_post_settle_drop_trailing_nl_zero_select_zero_delete",
               !res.ok && res.detail == "cleanup_aborted_content_changed"
               && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0 && buf == "A",
               "detail=\(res.detail ?? "") sel=\(SimEnv.selectCount) del=\(SimEnv.pidDeleteCount) buf=\(buf.debugDescription)")
    }

    // 正例 1a：ChatGPT ProseMirror 同构 1007 字（[94, 0, 32, ...]）+ \n\n->\n 持续折叠 + 文档首尾光标锚点 + 行首 NBSP + 尾单个 <br> + 2 块滞后 -> 完整提交
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let totalSteps = SkyLightDriver.buildTypingSteps(iso1007, maxUTF16Units: 16).count
        var steps: [String] = []
        var submitted: [String] = []
        var cleared = false
        func transform(_ raw: String) -> String {
            var s = raw
            while s.contains("\n\n") { s = s.replacingOccurrences(of: "\n\n", with: "\n") }
            s = s.components(separatedBy: "\n").map { line -> String in
                var cs = Array(line)
                var i = 0
                while i < cs.count && cs[i] == " " { cs[i] = "\u{00A0}"; i += 1 }
                return String(cs)
            }.joined(separator: "\n")
            if !s.isEmpty { s = "\u{200B}" + s + "\u{2060}\n" }
            return s
        }
        SimEnv.onSkylightChunk = { steps.append($0) }
        SimEnv.onSkylightShiftReturn = { steps.append("\n") }
        SimEnv.onSkylightReturn = { submitted.append(steps.joined()); steps.removeAll(); cleared = true }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            if cleared { return "" }
            let visible = steps.count >= totalSteps ? steps.joined() : steps.dropLast(min(2, steps.count)).joined()
            return transform(visible)
        }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: iso1007, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("r16_pos1a_chatgpt_iso1007_collapse_edge_anchors_nbsp_lag2_full_submit",
               iso1007.count == 1007
               && !res.ok && res.detail == "submit_unconfirmed_skylight_cleared"
               && submitted == [iso1007] && SimEnv.skylightReturnCount == 1
               && SimEnv.focusCalls == 0 && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.detail ?? "") subLen=\(submitted.first?.count ?? -1) ret=\(SimEnv.skylightReturnCount)")
    }

    // 正例 1b：1007 字在顶层空段 NBSP（\n\u{00A0}\n）+ 行内 NBSP + 尾 <br> + 1 块滞后下完整提交
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let totalSteps = SkyLightDriver.buildTypingSteps(iso1007, maxUTF16Units: 16).count
        var steps: [String] = []
        var submitted: [String] = []
        var cleared = false
        func transformTopNbsp(_ raw: String) -> String {
            if raw.isEmpty { return "" }
            let lines = raw.components(separatedBy: "\n").map { line -> String in
                line.isEmpty ? "\u{00A0}" : line.replacingOccurrences(of: " ", with: "\u{00A0}")
            }
            return lines.joined(separator: "\n") + "\n"
        }
        SimEnv.onSkylightChunk = { steps.append($0) }
        SimEnv.onSkylightShiftReturn = { steps.append("\n") }
        SimEnv.onSkylightReturn = { submitted.append(steps.joined()); steps.removeAll(); cleared = true }
        SimEnv.onReadValue = { elem in
            guard elem === ta else { return nil }
            if cleared { return "" }
            let visible = steps.count >= totalSteps ? steps.joined() : steps.dropLast(min(1, steps.count)).joined()
            return transformTopNbsp(visible)
        }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: iso1007, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("r16_pos1b_chatgpt_iso1007_top_nbsp_blank_para_trailing_br_full_submit",
               !res.ok && res.detail == "submit_unconfirmed_skylight_cleared"
               && submitted == [iso1007] && SimEnv.skylightReturnCount == 1
               && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.detail ?? "") subLen=\(submitted.first?.count ?? -1)")
    }

    // 正例 1c：1007 字在段落树 <p><br></p> 子节点重建模式下完整提交
    do {
        let (app, _, _, ta) = makeWebRig(proseMirror: true)
        ta.value = "\n"
        SimEnv.reset(app)
        configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var rawBuf = ""
        var submitted: [String] = []
        func syncTree() {
            ta.children.removeAll()
            if rawBuf.isEmpty { return }
            for para in rawBuf.components(separatedBy: "\n") {
                let grp = AXUIElement(role: "AXGroup")
                grp.add(AXUIElement(role: "AXStaticText", value: para.isEmpty ? "\n" : para))
                ta.add(grp)
            }
        }
        SimEnv.onSkylightChunk = { rawBuf += $0; syncTree() }
        SimEnv.onSkylightShiftReturn = { rawBuf += "\n"; syncTree() }
        SimEnv.onSkylightReturn = { submitted.append(rawBuf); rawBuf = ""; syncTree() }
        let res = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: iso1007, allowFlash: false, noSubmit: false, minIdleSeconds: 2.0
        )
        expect("r16_pos1c_chatgpt_iso1007_paragraph_tree_p_br_p_full_submit",
               !res.ok && res.detail == "submit_unconfirmed_skylight_cleared"
               && submitted == [iso1007] && SimEnv.skylightReturnCount == 1
               && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(res.detail ?? "") subLen=\(submitted.first?.count ?? -1)")
    }

    // 正例 2：noSubmit 在无任何篡改的干净纯文本 + 富文本段落树 + 富文本无损 NBSP/尾 <br> 写入后正常清理
    do {
        let cleanMultiline = "第一段干净写入验证文本\n\n   - 第二段带缩进正文"

        // 2a. 干净纯文本（AXWebArea 内 .ax 精确匹配）正常清理
        let (appPlain, _, _, taPlain) = makeWebRig(proseMirror: false)
        SimEnv.reset(appPlain)
        configure(.ax, taPlain)
        var pBuf = ""
        taPlain.onSetValue = { pBuf = $0; taPlain.value = $0 }
        SimEnv.onReadValue = { elem in elem === taPlain ? pBuf : nil }
        SimEnv.onDelete = { pBuf = ""; taPlain.value = "" }
        let rPlain = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: cleanMultiline, allowFlash: false, noSubmit: true
        )
        let plainOk = rPlain.ok && (rPlain.detail ?? "").hasPrefix("tier1_no_submit_verified:")
            && SimEnv.selectCount == 1 && SimEnv.pidDeleteCount == 1 && pBuf.isEmpty

        // 2b. 干净富文本段落树 <p><br></p>（精确还原 \n\n）正常清理
        let (appTree, _, _, taTree) = makeWebRig(proseMirror: true)
        taTree.value = "\n"
        SimEnv.reset(appTree)
        configure(.sky, taTree)
        var tBuf = ""
        func syncTree2() {
            taTree.children.removeAll()
            if tBuf.isEmpty { return }
            for para in tBuf.components(separatedBy: "\n") {
                let grp = AXUIElement(role: "AXGroup")
                grp.add(AXUIElement(role: "AXStaticText", value: para.isEmpty ? "\n" : para))
                taTree.add(grp)
            }
        }
        SimEnv.onSkylightChunk = { tBuf += $0; syncTree2() }
        SimEnv.onSkylightShiftReturn = { tBuf += "\n"; syncTree2() }
        SimEnv.onDelete = { tBuf = ""; syncTree2() }
        let rTree = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: cleanMultiline, allowFlash: false, noSubmit: true
        )
        let treeOk = rTree.ok && (rTree.detail ?? "").hasPrefix("skylight_no_submit_verified:")
            && SimEnv.selectCount == 1 && SimEnv.pidDeleteCount == 1 && tBuf.isEmpty

        // 2c. 干净 ProseMirror 无损 NBSP 空段 + 行内 NBSP + 持续尾 <br>（零折叠、零漂移）正常清理
        let (appRich, _, _, taRich) = makeWebRig(proseMirror: true)
        SimEnv.reset(appRich)
        configure(.sky, taRich)
        var rBuf = ""
        SimEnv.onSkylightChunk = { rBuf += $0 }
        SimEnv.onSkylightShiftReturn = { rBuf += "\n" }
        SimEnv.onDelete = { rBuf = "" }
        SimEnv.onReadValue = { elem in
            guard elem === taRich else { return nil }
            if rBuf.isEmpty { return "" }
            let lines = rBuf.components(separatedBy: "\n").map { line -> String in
                line.isEmpty ? "\u{00A0}" : line.replacingOccurrences(of: " ", with: "\u{00A0}")
            }
            return "\u{200B}" + lines.joined(separator: "\n") + "\n"
        }
        let rRich = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: cleanMultiline, allowFlash: false, noSubmit: true
        )
        let richOk = rRich.ok && (rRich.detail ?? "").hasPrefix("skylight_no_submit_verified:")
            && SimEnv.selectCount == 1 && SimEnv.pidDeleteCount == 1 && rBuf.isEmpty

        expect("r16_pos2_nosubmit_clean_plain_and_lossless_richtext_cleanup_ok",
               plainOk && treeOk && richOk,
               "plain=\(rPlain.detail ?? "") tree=\(rTree.detail ?? "") rich=\(rRich.detail ?? "")")
    }

    // ------------------------------------------------------------------
    // 两组 1007 字的行长、缩进和分块边界。仅保留复现所需的结构，用合成内容避免记录真实会话。
    func makeIndentedReport(_ lengths: [Int], headings: [Int]) -> String {
        lengths.enumerated().map { i, n -> String in
            guard n > 0 else { return "" }
            let lead = i == 0 ? "【报告】" : headings.firstIndex(of: i).map { "\($0 + 1). " } ?? "   - "
            let body = "行\(i) 内容 abc 中文 "
            return lead + String(String(repeating: body, count: n / body.count + 1).prefix(n - lead.count))
        }.joined(separator: "\n")
    }
    let live1007 = makeIndentedReport([94, 0, 26, 116, 86, 98, 49, 121, 153, 28, 226], headings: [2, 6, 9])
    let followup1007 = makeIndentedReport([94, 0, 39, 92, 136, 44, 120, 173, 21, 118, 160], headings: [2, 5, 8])

    // Electron 44 的 macOS AX 实测。顶层 "A   \n- B" 与段落树 ["A", "   - B"] 表示同一输入。
    // 用固定行首和字面替换模拟宿主，避免拿生产投影函数生成自己的期望值。
    do {
        func replay(_ name: String, _ text: String, submit: Bool, cleanup: Bool = false,
                    drift: Bool = false,
                    mutating: @escaping (String, inout String, inout [String]) -> Void = { _,_,_ in }) {
            let (app, _, _, ta) = makeWebRig(proseMirror: true)
            SimEnv.reset(app)
            configure(.sky, ta)
            var buf = ""
            var sent: [String] = []
            func append(_ chunk: String) {
                buf += chunk
                var lines = buf.components(separatedBy: "\n")
                var top = buf.replacingOccurrences(of: "\n   - ", with: "   \n- ")
                    .replacingOccurrences(of: "\n\n1.", with: "\n1.")
                mutating(buf, &top, &lines)
                ta.value = top
                ta.children.removeAll()
                for line in lines {
                    let group = AXUIElement(role: "AXGroup")
                    if line.isEmpty { group.subrole = "AXEmptyGroup" }
                    else { group.add(AXUIElement(role: "AXStaticText", value: line)) }
                    ta.add(group)
                }
            }
            SimEnv.onSkylightChunk = { append($0) }
            SimEnv.onSkylightShiftReturn = { append("\n") }
            SimEnv.onSkylightReturn = { sent.append(buf); ta.value = ""; ta.children.removeAll() }
            if drift {
                var reads = 0
                SimEnv.onReadValue = { elem in
                    guard elem === ta, buf == text else { return nil }
                    reads += 1
                    return reads > 1 ? buf : ta.value
                }
            }
            let r = AXTreeReader.backgroundSend(appName: "ChatGPT", pid: 1, windowTitle: nil,
                sessionTitle: "TargetSession", text: text, allowFlash: false, noSubmit: cleanup)
            let exact = sent.count == 1 && sent[0].utf8.elementsEqual(text.utf8)
            let diag = r.readbackFailure
            let ok = submit ? (exact && r.detail == "submit_unconfirmed_skylight_cleared" && diag == nil)
                : (sent.isEmpty && r.detail == (drift ? "text_truncated_or_mismatch" : "write_unverified_unreadable")
                   && diag?.cause == (drift ? "top_projection_changed" : "projection_blocks_mismatch")
                   && diag?.postedUTF16 == buf.utf16.count && diag?.paragraphCount == ta.children.count
                   && diag?.phase == (drift ? .authorize : (buf == text ? .settle : .prefix)))
            expect("chromium_indent_" + name, !r.ok && ok && SimEnv.skylightReturnCount == (submit ? 1 : 0)
                   && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0 && SimEnv.focusCalls == 0
                   && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0 && SimEnv.pidReturnCount == 0,
                   "detail=\(r.detail ?? "") steps=\(SimEnv.skylightChunkCount + SimEnv.skylightShiftReturnCount) utf16=\(buf.utf16.count) sent=\(sent.count)")
        }
        replay("short_70", String(repeating: "文", count: 70), submit: true)
        replay("long_plain_1007", String(repeating: "文", count: 1007), submit: true)
        replay("long_flush_1007", followup1007.replacingOccurrences(of: "   - ", with: "abc- "), submit: true)
        replay("first_1007", live1007, submit: true)
        replay("second_1007", followup1007, submit: true)
        let brief = "A\n   - B"
        replay("tiny", brief, submit: true)
        replay("wrong_count", brief, submit: false) { s, top, _ in if s == brief { top = "A  \n- B" } }
        replay("partial", brief, submit: false) { s, top, _ in if s == brief { top = "A  \n - B" } }
        replay("tab", brief, submit: false) { s, top, _ in if s == brief { top = "A\t  \n- B" } }
        replay("stale_tree", brief, submit: false) { s, _, lines in if s == brief { lines[1] = "   - C" } }
        // 两种正文可产生同一顶层字符串，务必将段落树逐字节绑定到本次已写内容。
        replay("shifted_tree", brief, submit: false) { s, _, lines in if s == brief { lines = ["A ", "  - B"] } }
        replay("wrong_slot", "A\n   - B\nC", submit: false) { s, top, _ in
            if s.hasSuffix("C") { top = "A\n- B   \nC" }
        }
        replay("no_cleanup", brief, submit: false, cleanup: true)
        replay("top_changed_after_settle", brief, submit: false, drift: true)
        replay("mismatch_while_typing", followup1007, submit: false) { s, top, _ in
            if s.utf16.count == 152 { top += "!" }
        }
    }

    // 3) 真实 ChatGPT.app（Chromium ProseMirror AX）现场反例复现：
    //    Step 8 键入 `\n\n` 时顶层 AXValue 为 `line0\n\n`（槽位展开至 2），
    //    Step 9 键入第三段首块后顶层 AXValue 省略中间空段仅返 `line0\nline2`（111字），
    //    但直接子节点 AXChildren 仍明确保留 `[AXGroup(line0), AXGroup(AXEmptyGroup), AXGroup(line2)]`。
    //    正例经段落树合并还原精确 `\n\n`（112字）并走完 1007 字整文投递；
    //    负例 1（用户真删空行，AXEmptyGroup 消失）仍拦截为 chunk_overwrite_detected；
    //    负例 2（多添空行，出现 2 个 AXEmptyGroup）仍拦截为 chunk_overwrite_detected。
    // ------------------------------------------------------------------
    do {
        func chromiumDropMidBlankTopValue(_ raw: String) -> String {
            // 复刻实机 ChatGPT.app（Chromium AX）：末尾连续 `\n` 原样暴露，但夹在两个非空段落之间的 `\n\n` 在顶层 AXValue 被压为 `\n`
            var tail = ""
            var core = raw
            while core.hasSuffix("\n") {
                tail.append("\n")
                core.removeLast()
            }
            while core.contains("\n\n") {
                core = core.replacingOccurrences(of: "\n\n", with: "\n")
            }
            return core + tail
        }

        // 正例：真实 ChatGPT.app AXValue 省略中间空段 + AXChildren 保留 AXEmptyGroup -> 完整投递 1007 字
        let (appOk, _, _, taOk) = makeWebRig(proseMirror: true)
        SimEnv.reset(appOk)
        configure(.sky, taOk)
        var okBuf = ""
        var okSubmitted = ""
        func syncChatGPTDom(_ elem: AXUIElement, _ buf: String, deleteBlankAfterExpand: Bool = false, injectExtraBlank: Bool = false) {
            elem.children.removeAll()
            guard !buf.isEmpty else {
                elem.value = ""
                return
            }
            var logical = buf
            if deleteBlankAfterExpand && logical.contains("\n\n1.") {
                logical = logical.replacingOccurrences(of: "\n\n1.", with: "\n1.")
            } else if injectExtraBlank && logical.contains("\n\n1.") {
                logical = logical.replacingOccurrences(of: "\n\n1.", with: "\n\n\n1.")
            }
            elem.value = chromiumDropMidBlankTopValue(logical)
            for para in logical.components(separatedBy: "\n") {
                if para.isEmpty {
                    let emptyGrp = AXUIElement(role: "AXGroup")
                    emptyGrp.subrole = "AXEmptyGroup"
                    elem.add(emptyGrp)
                } else {
                    let grp = AXUIElement(role: "AXGroup")
                    grp.add(AXUIElement(role: "AXStaticText", value: para))
                    elem.add(grp)
                }
            }
        }
        SimEnv.onSkylightChunk = { okBuf += $0; syncChatGPTDom(taOk, okBuf) }
        SimEnv.onSkylightShiftReturn = { okBuf += "\n"; syncChatGPTDom(taOk, okBuf) }
        SimEnv.onSkylightReturn = { okSubmitted = okBuf; okBuf = ""; syncChatGPTDom(taOk, okBuf) }
        let resLiveOk = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: live1007, allowFlash: false
        )
        let posLiveOk = !resLiveOk.ok && resLiveOk.detail == "submit_unconfirmed_skylight_cleared"
            && okSubmitted == live1007 && SimEnv.skylightReturnCount == 1
            && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0

        // 负例 1：用户真的删掉空行（AXEmptyGroup 同步消失）-> 必拒为 chunk_overwrite_detected，0 提交
        let (appDel, _, _, taDel) = makeWebRig(proseMirror: true)
        SimEnv.reset(appDel)
        configure(.sky, taDel)
        var delBuf = ""
        SimEnv.onSkylightChunk = { delBuf += $0; syncChatGPTDom(taDel, delBuf, deleteBlankAfterExpand: true) }
        SimEnv.onSkylightShiftReturn = { delBuf += "\n"; syncChatGPTDom(taDel, delBuf, deleteBlankAfterExpand: true) }
        let resLiveDel = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: live1007, allowFlash: false
        )
        let negDelOk = !resLiveDel.ok && resLiveDel.detail == "chunk_overwrite_detected" && SimEnv.skylightReturnCount == 0

        // 负例 2：用户多添一个空行（出现 2 个 AXEmptyGroup -> \n\n\n）-> 必拒为 chunk_overwrite_detected，0 提交
        let (appExtra, _, _, taExtra) = makeWebRig(proseMirror: true)
        SimEnv.reset(appExtra)
        configure(.sky, taExtra)
        var extraBuf = ""
        SimEnv.onSkylightChunk = { extraBuf += $0; syncChatGPTDom(taExtra, extraBuf, injectExtraBlank: true) }
        SimEnv.onSkylightShiftReturn = { extraBuf += "\n"; syncChatGPTDom(taExtra, extraBuf, injectExtraBlank: true) }
        let resLiveExtra = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: live1007, allowFlash: false
        )
        let negExtraOk = !resLiveExtra.ok && resLiveExtra.detail == "chunk_overwrite_detected" && SimEnv.skylightReturnCount == 0

        expect("r16_pos3_live_chatgpt_axemptygroup_mid_blank_para_and_adversarial_negatives",
               posLiveOk && negDelOk && negExtraOk,
               "pos=\(resLiveOk.ok)/\(resLiveOk.detail ?? "") del=\(resLiveDel.ok)/\(resLiveDel.detail ?? "") extra=\(resLiveExtra.ok)/\(resLiveExtra.detail ?? "")")
    }

    // ------------------------------------------------------------------
    // 4) R16F 逐位置分段合并校验与矛盾结构阻断（提交 + 清理双拦）：
    //    覆盖 Codex 19:04 跨段反例("A\n\nB\nC" vs "A\nB\n\n\nC")、前导空行丢失/多出、
    //    尾空行丢失/多出、空白行 vs 空段、异步过期子树、同级多段、瞬时滞后收敛。
    // ------------------------------------------------------------------
    do {
        typealias Eq = DesktopActor.ComposerReadbackEquivalence
        typealias N = Eq.RichTextAXNode

        func paraNode(_ text: String) -> N {
            if text.isEmpty { return N(role: "AXGroup", children: []) }
            return N(role: "AXGroup", children: [N(role: "AXStaticText", value: text)])
        }
        func treeFrom(_ paras: [String]) -> N {
            N(role: "AXTextArea", children: paras.map(paraNode))
        }

        // 4a) 跨段矛盾反例：顶层 "A\n\nB\nC" (gaps=[2,1]) vs 树 "A\nB\n\n\nC" (gaps=[1,3]) -> 第 0 处已少一行，必判 contradiction！
        let crossSlot = Eq.resolveTopAndParagraphTree(topRaw: "A\n\nB\nC", root: treeFrom(["A", "B", "", "", "C"]))
        let crossSlotBlocked: Bool = { if case .contradiction = crossSlot { return true }; return false }()

        // 4b) 前导空行丢失与多出
        let leadLost = Eq.resolveTopAndParagraphTree(topRaw: "\nA\nB", root: treeFrom(["A", "", "B"]))
        let leadLostBlocked: Bool = { if case .contradiction = leadLost { return true }; return false }()
        let leadExtra = Eq.resolveTopAndParagraphTree(topRaw: "A\nB", root: treeFrom(["", "A", "B"]))
        let leadExtraBlocked: Bool = { if case .contradiction = leadExtra { return true }; return false }()

        // 4c) 尾部空行丢失与多出
        let trailLost = Eq.resolveTopAndParagraphTree(topRaw: "A\n", root: treeFrom(["A"]))
        let trailLostBlocked: Bool = { if case .contradiction = trailLost { return true }; return false }()
        let trailExtra = Eq.resolveTopAndParagraphTree(topRaw: "A", root: treeFrom(["A", ""]))
        let trailExtraBlocked: Bool = { if case .contradiction = trailExtra { return true }; return false }()

        // 4d) 空白行绝不吞空白："A\n   \nB" vs "A\n\nB" 双向矛盾；一致时精确保留 "   "
        let wsVsBlank = Eq.resolveTopAndParagraphTree(topRaw: "A\n   \nB", root: treeFrom(["A", "", "B"]))
        let wsVsBlankBlocked: Bool = { if case .contradiction = wsVsBlank { return true }; return false }()
        let blankVsWs = Eq.resolveTopAndParagraphTree(topRaw: "A\n\nB", root: treeFrom(["A", "   ", "B"]))
        let blankVsWsBlocked: Bool = { if case .contradiction = blankVsWs { return true }; return false }()
        let wsExact = Eq.resolveTopAndParagraphTree(topRaw: "A\n   \nB", root: treeFrom(["A", "   ", "B"]))
        let wsExactOk = (wsExact == .resolved("A\n   \nB"))

        // 4e) 异步过期子树、同级多段、部分折叠矛盾 (top=2, tree=3)
        let staleTree = Eq.resolveTopAndParagraphTree(topRaw: "A\nB123", root: treeFrom(["A", "B"]))
        let staleBlocked: Bool = { if case .contradiction = staleTree { return true }; return false }()
        let extraSib = Eq.resolveTopAndParagraphTree(topRaw: "A\nB", root: treeFrom(["A", "B", "C"]))
        let extraSibBlocked: Bool = { if case .contradiction = extraSib { return true }; return false }()
        let partialCollapse = Eq.resolveTopAndParagraphTree(topRaw: "A\n\nB", root: treeFrom(["A", "", "", "B"]))
        let partialBlocked: Bool = { if case .contradiction = partialCollapse { return true }; return false }()

        // 4f) 真机 111/112（94/空/16）精确合法还原 & 多空段逐位均满足 top=1/tree=2 合法还原
        let live112 = Eq.resolveTopAndParagraphTree(
            topRaw: "第一段94字\n1. 第二段16字",
            root: treeFrom(["第一段94字", "", "1. 第二段16字"])
        )
        let live112Ok = (live112 == .resolved("第一段94字\n\n1. 第二段16字"))
        let multiBlank = Eq.resolveTopAndParagraphTree(
            topRaw: "A\nB\nC",
            root: treeFrom(["A", "", "B", "", "C"])
        )
        let multiBlankOk = (multiBlank == .resolved("A\n\nB\n\nC"))

        // 4g) 矛盾结构在真实 backgroundSend 的提交路径与 noSubmit 清理路径中均被拦截（0 Return / 0 Cmd+A / 0 Delete）
        let (appSub, _, _, taSub) = makeWebRig(proseMirror: true)
        SimEnv.reset(appSub)
        configure(.sky, taSub)
        var sBuf = ""
        func syncContradictory(_ elem: AXUIElement, _ buf: String) {
            elem.children.removeAll()
            elem.value = buf
            if buf == "A\n\nB\nC" {
                // 顶层 "A\n\nB\nC"，但子树变成 "A\nB\n\n\nC" 跨段矛盾！
                for p in ["A", "B", "", "", "C"] {
                    let g = AXUIElement(role: "AXGroup")
                    if !p.isEmpty { g.add(AXUIElement(role: "AXStaticText", value: p)) }
                    elem.add(g)
                }
            } else {
                for p in buf.components(separatedBy: "\n") {
                    let g = AXUIElement(role: "AXGroup")
                    if !p.isEmpty { g.add(AXUIElement(role: "AXStaticText", value: p)) }
                    elem.add(g)
                }
            }
        }
        SimEnv.onSkylightChunk = { sBuf += $0; syncContradictory(taSub, sBuf) }
        SimEnv.onSkylightShiftReturn = { sBuf += "\n"; syncContradictory(taSub, sBuf) }
        let resSubBlocked = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\n\nB\nC", allowFlash: false, noSubmit: false
        )
        let submitBlockedOk = !resSubBlocked.ok && SimEnv.skylightReturnCount == 0

        let (appClean, _, _, taClean) = makeWebRig(proseMirror: true)
        SimEnv.reset(appClean)
        configure(.sky, taClean)
        var cBuf = ""
        SimEnv.onSkylightChunk = { cBuf += $0; syncContradictory(taClean, cBuf) }
        SimEnv.onSkylightShiftReturn = { cBuf += "\n"; syncContradictory(taClean, cBuf) }
        let resCleanBlocked = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "A\n\nB\nC", allowFlash: false, noSubmit: true
        )
        let cleanupBlockedOk = !resCleanBlocked.ok && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 4h) 瞬时异步子树滞后（写中首次读取滞后 1 帧，第 2 次读取收敛一致）-> 正常完成 1007 字投递
        let (appAsync, _, _, taAsync) = makeWebRig(proseMirror: true)
        SimEnv.reset(appAsync)
        configure(.sky, taAsync)
        var aBuf = ""
        var prevBuf = ""
        var readSeq = 0
        var asyncSubmitted = ""
        func applyAsyncTree(_ elem: AXUIElement, _ treeText: String) {
            elem.children.removeAll()
            guard !treeText.isEmpty else { return }
            for p in treeText.components(separatedBy: "\n") {
                let g = AXUIElement(role: "AXGroup")
                if !p.isEmpty { g.add(AXUIElement(role: "AXStaticText", value: p)) }
                elem.add(g)
            }
        }
        SimEnv.onSkylightChunk = { prevBuf = aBuf; aBuf += $0; readSeq = 0; taAsync.value = aBuf; applyAsyncTree(taAsync, prevBuf) }
        SimEnv.onSkylightShiftReturn = { prevBuf = aBuf; aBuf += "\n"; readSeq = 0; taAsync.value = aBuf; applyAsyncTree(taAsync, prevBuf) }
        SimEnv.onSkylightReturn = { asyncSubmitted = aBuf; aBuf = ""; prevBuf = ""; taAsync.value = ""; taAsync.children.removeAll() }
        SimEnv.onReadValue = { elem in
            guard elem === taAsync else { return nil }
            readSeq += 1
            if readSeq >= 2 {
                applyAsyncTree(taAsync, aBuf)
            }
            return aBuf
        }
        let resAsync = AXTreeReader.backgroundSend(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            text: "第一行94字样本\n\n   - 缩进第二段\n   - 缩进第三段", allowFlash: false
        )
        let asyncOk = !resAsync.ok && resAsync.detail == "submit_unconfirmed_skylight_cleared"
            && asyncSubmitted == "第一行94字样本\n\n   - 缩进第二段\n   - 缩进第三段"

        expect("r16f_1_per_position_projection_contradiction_blocks_submit_and_cleanup",
               crossSlotBlocked && leadLostBlocked && leadExtraBlocked && trailLostBlocked && trailExtraBlocked
               && wsVsBlankBlocked && blankVsWsBlocked && wsExactOk
               && staleBlocked && extraSibBlocked && partialBlocked
               && live112Ok && multiBlankOk && submitBlockedOk && cleanupBlockedOk && asyncOk,
               "cross=\(crossSlotBlocked) lead=\(leadLostBlocked)/\(leadExtraBlocked) trail=\(trailLostBlocked)/\(trailExtraBlocked) ws=\(wsVsBlankBlocked)/\(blankVsWsBlocked)/\(wsExactOk) stale=\(staleBlocked) sib=\(extraSibBlocked) part=\(partialBlocked) live=\(live112Ok) sub=\(submitBlockedOk) cln=\(cleanupBlockedOk) async=\(asyncOk)")
    }

    // ------------------------------------------------------------------
    // 5) R16F 受保护精确残文撤回（retractExactResidue）正反例全覆盖（含 19:34 全部评审条款）：
    //    dry-run、AXSelectedTextRange 与 Cmd+A 核验选区后后台单次撤回、同原单换 token 仍阻断、
    //    已空零删除、前台、错会话、两个可用正文框、焦点查询失败、选择事件丢失、仅选中末段、
    //    用户改选区、CR/LF 原始差异拒认（零归一化）、附件、改一字、投影矛盾、段落结构不符、
    //    点击前切前台（零点击零选择零删除）与删前切前台（零删除）。
    // ------------------------------------------------------------------
    do {
        let p0 = "【同构样本-0001】本段用于隔离验证富文本段落树空行还原与受保护精确撤回逻辑，严格保持九十四字符首行长度、空段落与十六字符末段结构，不依赖任何真实私有会话或现场正文内容并逐字节严格核验。"
        let p2 = "1. 三项结构校验样本（合成 +"
        precondition(p0.count == 94 && p2.count == 16)
        let expected112 = p0 + "\n\n" + p2
        let expectedTop111 = p0 + "\n" + p2
        let shaFull = AXTreeReader.sha256Hex(expected112 + " 其余合成正文内容")
        let sha112 = AXTreeReader.sha256Hex(expected112)
        let shaTop111 = AXTreeReader.sha256Hex(expectedTop111)
        let synConv = "conv-1122334455667788"
        let synMsg = "msg-1122334455667788"
        let tmpClaimDir = NSTemporaryDirectory() + "syn-retract-unit-\(ProcessInfo.processInfo.processIdentifier)-\(UUID().uuidString.prefix(8))"
        try? FileManager.default.createDirectory(atPath: tmpClaimDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(atPath: tmpClaimDir) }

        func setupResidueRig(
            topVal: String = expectedTop111,
            paras: [String] = [p0, "", p2],
            inBg: Bool = true,
            wireCmdASelect: Bool = true,
            rangeSettable: Bool = false
        ) -> (AXUIElement, AXUIElement, AXUIElement) {
            let (app, win, _, ta) = makeWebRig(proseMirror: true)
            SimEnv.reset(app)
            configure(.sky, ta)
            NSWorkspace.shared.frontmostApplication = NSRunningApplication(inBg ? 999 : 1)
            ta.value = topVal
            ta.numberOfCharacters = topVal.utf16.count
            ta.selectedRangeSettable = rangeSettable
            ta.selectedText = ""
            ta.selectedRange = CFRange(location: 0, length: 0)
            ta.children.removeAll()
            for p in paras {
                let g = AXUIElement(role: "AXGroup")
                if p.isEmpty { g.subrole = "AXEmptyGroup" } else { g.add(AXUIElement(role: "AXStaticText", value: p)) }
                ta.add(g)
            }
            app.focusedElement = ta
            if rangeSettable {
                ta.onSetSelectedRange = { rng in
                    if rng.location == 0 && rng.length == (ta.value ?? "").utf16.count {
                        ta.selectedText = ta.value ?? ""
                    }
                }
            }
            if wireCmdASelect {
                SimEnv.onSelect = {
                    let cur = ta.value ?? ""
                    ta.selectedText = cur
                    ta.selectedRange = CFRange(location: 0, length: cur.utf16.count)
                }
            }
            SimEnv.onDelete = {
                ta.value = ""
                ta.children.removeAll()
                ta.selectedText = ""
                ta.selectedRange = CFRange(location: 0, length: 0)
                ta.numberOfCharacters = 0
            }
            return (app, win, ta)
        }

        // Antigravity 用同一组的两个叶子分别表示标记和正文，换行只出现在顶层。
        let prepared = String(repeating: "c", count: 32)
        let header = "[synapse:\(prepared)]"
        let tail = "原会话后台测试正文"
        let prefix = header + "\n\n" + tail
        let prefixSHA = AXTreeReader.sha256Hex(prefix)
        func groupedRig(_ area: AXUIElement, _ first: String, _ last: String) {
            area.children.removeAll()
            let g = AXUIElement(role: "AXGroup")
            g.add(AXUIElement(role: "AXStaticText", value: first))
            g.add(AXUIElement(role: "AXStaticText", value: last))
            area.add(g)
        }
        func groupedRetraction(_ name: String, _ rid: String, _ top: String, _ first: String, _ last: String,
                               expectDelete: Bool, dry: Bool = false) {
            let (_, _, area) = setupResidueRig(topVal: top, paras: [])
            groupedRig(area, first, last)
            let draftBlocked = AXTreeReader.readComposerText(area) == nil
            let r = AXTreeReader.retractExactResidue(
                appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
                receiptId: rid, conversationId: synConv, messageId: synMsg,
                expectedFullSha256: AXTreeReader.sha256Hex(prefix + "尾"), expectedSha256: prefixSHA,
                expectedTextLen: prefix.count, expectedTopSha256: prefixSHA, expectedParagraphLengths: [42, 0, tail.count],
                claimDir: tmpClaimDir, claimToken: "AGY-DRY-TEST", dryRun: dry, requireBackground: true)
            let verified = r.deleted && r.verifiedEmpty && r.selectionVerified && SimEnv.pidDeleteCount == 1
            let noChange = !r.deleted && SimEnv.pidDeleteCount == 0 && SimEnv.selectCount == 0
                && SimEnv.skyClickCount == 0 && area.value == top
            expect("prepared_group_" + name, draftBlocked && r.ok == (expectDelete || dry)
                   && (expectDelete ? verified : noChange) && !r.focusStolen, r.detail)
        }
        groupedRetraction("other_id", String(repeating: "a", count: 32), prefix, header, tail, expectDelete: false)
        groupedRetraction("ordinary", "send-00001111aabb", prefix, header, tail, expectDelete: false)
        groupedRetraction("changed_leaf", prepared, prefix, header, tail + "!", expectDelete: false)
        groupedRetraction("shifted_boundary", prepared, prefix, header + "原", String(tail.dropFirst()), expectDelete: false)
        groupedRetraction("changed_top", prepared, prefix + "!", header, tail, expectDelete: false)
        groupedRetraction("dry", prepared, prefix, header, tail, expectDelete: false, dry: true)
        groupedRetraction("exact", prepared, prefix, header, tail, expectDelete: true)
        groupedRetraction("consumed", prepared, prefix, header, tail, expectDelete: false)

        for (i, scenario) in ["exact", "empty", "dry", "foreground", "origin_draft", "user_switch", "remounted_start", "input_during_check"].enumerated() {
            let rig = R15FixMultiSessionRig(appTitle: "Antigravity", useSelectionFlag: true, useTitleUpdate: true)
            rig.attachHooks()
            let id = String(repeating: "e", count: 31) + String(i)
            let marker = "[synapse:\(id)]"
            let text = marker + "\n\n" + tail
            let hash = AXTreeReader.sha256Hex(text)
            let old = URL(fileURLWithPath: tmpClaimDir).appendingPathComponent(id + ".json")
            let proof: [String: Any] = [
                "version": 2, "receiptId": id, "messageId": synMsg, "conversationId": synConv,
                "claimToken": "ORIGINAL", "state": "aborted_before_delete", "detail": "retract_aborted_focus_changed",
                "expectedSha256": hash, "selectionVerified": false, "deleted": false, "verifiedEmpty": false, "targetInBackground": true
            ]
            let data = try! JSONSerialization.data(withJSONObject: proof)
            try! data.write(to: old)
            try! FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: old.path)
            if scenario == "foreground" { NSWorkspace.shared.frontmostApplication = NSRunningApplication(1) }
            if scenario == "origin_draft" { rig.draftsBySession["OrigA"] = "local" }
            if scenario != "empty" { rig.draftsBySession["TargetB"] = text }
            let area = rig.input
            rig.onSwitchEvent = { [weak rig] _, name in
                guard let r = rig, name == "TargetB" else { return }
                if scenario == "user_switch" { r.switchExternally(to: "ThirdC"); return }
                if scenario == "empty" { return }
                groupedRig(area, marker, tail)
                r.app.focusedElement = area
                area.focused = true
                area.numberOfCharacters = text.utf16.count
                area.selectedText = ""
                area.selectedRange = CFRange(location: scenario == "remounted_start" || scenario == "input_during_check" ? 0 : text.utf16.count, length: 0)
            }
            SimEnv.onSleep = { usec in
                if scenario == "input_during_check" && usec == 180_000 {
                    rig.draftsBySession["TargetB"] = text + "!"
                    area.value = text + "!"
                }
            }
            SimEnv.onSelect = {
                area.selectedText = text
                area.selectedRange = CFRange(location: 0, length: text.utf16.count)
            }
            SimEnv.onDelete = {
                rig.draftsBySession[rig.currentSession] = ""
                area.value = ""; area.children.removeAll()
            }
            let r = AXTreeReader.retractExactResidue(
                appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "TargetB",
                receiptId: id, conversationId: synConv, messageId: synMsg,
                expectedFullSha256: AXTreeReader.sha256Hex(text+"尾"), expectedSha256: hash, expectedTextLen: text.count,
                expectedTopSha256: hash, expectedParagraphLengths: [42,0,tail.count], claimDir: tmpClaimDir, claimToken: "APPROVED",
                reauthorizedFocusAbort: AXTreeReader.sha256Hex(String(decoding: data, as: UTF8.self)),
                visitInBackground: true, dryRun: scenario == "dry")
            let success = scenario == "exact" || scenario == "empty"
            let count = scenario == "exact" ? 1 : 0
            let expectedSession = scenario == "user_switch" ? "ThirdC" : (scenario == "input_during_check" ? "TargetB" : "OrigA")
            let intact = rig.currentSession == expectedSession
                && (scenario != "origin_draft" || rig.draftsBySession["OrigA"] == "local")
            let restored: Bool
            if scenario == "remounted_start" || scenario == "input_during_check" {
                let unchanged = scenario == "remounted_start"
                restored = r.dryRun && !r.deleted && r.originalSessionRestored == unchanged &&
                    r.detail == "retract_aborted_selection_changed" && r.observedSelectedRange == "0,0" &&
                    SimEnv.selectCount == 0 && rig.draftsBySession["TargetB"] == (unchanged ? text : text+"!") &&
                    !FileManager.default.fileExists(atPath: tmpClaimDir + "/" + id + ".focus-retry.json")
            } else {
                restored = success ? r.originalSessionRestored == true : (scenario == "user_switch" || SimEnv.pressCount == 0)
            }
            expect("retract_background_visit_" + scenario,
                   r.ok == success && intact && restored && r.verifiedEmpty == success && SimEnv.pidDeleteCount == count
                   && SimEnv.focusCalls == 0 && rig.submittedBySession.isEmpty && (try? Data(contentsOf: old)) == data,
                   r.detail + " " + (r.restoreDetail ?? "") + " " + rig.currentSession)
        }

        // 人工再授权只处理明确的焦点失败。原租约必须只读，摘要不能转用，任何状态下都不能第三次尝试。
        for (idx, scenario) in ["document", "wrong_proof", "other_element", "changed_caret", "partial",
                                 "taken_over", "unknown", "lost_focus", "missing_focus",
                                 "start_ok", "start_end", "start_other", "start_range", "start_visit", "start_denied",
                                 "start_no_value", "start_read_failure", "start_empty_failure", "start_full_diff",
                                 "start_move", "start_nonempty", "start_full_failure"].enumerated() {
            let rid = String(repeating: "d", count: 30) + String(format: "%02x", idx)
            let start = scenario.hasPrefix("start_") && scenario != "start_denied"
            let marker = "[synapse:\(rid)]"
            let text = marker + "\n\n" + tail
            let digest = AXTreeReader.sha256Hex(text)
            let original = URL(fileURLWithPath: tmpClaimDir).appendingPathComponent(rid + ".json")
            let extra = URL(fileURLWithPath: tmpClaimDir).appendingPathComponent(rid + ".focus-retry.json")
            let previous: [String: Any] = [
                "version": 2, "receiptId": rid, "messageId": synMsg, "conversationId": synConv,
                "claimToken": "ORIGINAL", "state": scenario == "unknown" ? "unknown" : "aborted_before_delete",
                "detail": "retract_aborted_focus_changed", "expectedSha256": digest,
                "selectionVerified": false, "deleted": false, "verifiedEmpty": false, "targetInBackground": true,
            ]
            let bytes = try! JSONSerialization.data(withJSONObject: previous)
            try! bytes.write(to: original)
            try! FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: original.path)
            let proof = AXTreeReader.sha256Hex(String(decoding: bytes, as: UTF8.self))
            let (app, _, area) = setupResidueRig(topVal: text, paras: [], rangeSettable: true)
            groupedRig(area, marker, tail)
            let offset = scenario == "changed_caret" || scenario == "start_other" ? 1 :
                (scenario.hasPrefix("start_") && scenario != "start_end" ? 0 : text.utf16.count)
            area.selectedRange = CFRange(location: offset, length: scenario == "start_range" ? 1 : 0)
            if ["start_no_value", "start_read_failure", "start_empty_failure", "start_full_diff",
                "start_move", "start_nonempty", "start_full_failure"].contains(scenario) {
                area.selectedText = nil
                area.selectedTextUnreadable = scenario == "start_read_failure"
                area.onReadRange = { [weak area] range in
                    guard range.location == 0 else { return nil }
                    if range.length == 0 {
                        if scenario == "start_empty_failure" { return nil }
                        if scenario == "start_move" { area?.selectedRange = CFRange(location: 1, length: 0) }
                        return scenario == "start_nonempty" ? "字" : ""
                    }
                    guard range.length == text.utf16.count, scenario != "start_full_failure" else { return nil }
                    return scenario == "start_full_diff" ? String(text.dropLast()) + "变" : text
                }
            }
            area.focused = false
            app.focusedElement = scenario == "other_element" ? AXUIElement(role: "AXButton") : area.parent
            app.focusedQueryFails = scenario == "missing_focus"
            SimEnv.onSkyClick = { _, _ in
                if scenario != "lost_focus" { app.focusedElement = area }
                if scenario == "taken_over" { NSWorkspace.shared.frontmostApplication = NSRunningApplication(1) }
                return true
            }
            if scenario == "partial" {
                area.onSetSelectedRange = { _ in
                    area.selectedRange = CFRange(location: 44, length: tail.utf16.count)
                    area.selectedText = tail
                }
            }
            func authorized(_ token: String, _ approval: String?) -> AXTreeReader.RetractResidueResultDTO {
                AXTreeReader.retractExactResidue(
                    appName: "Antigravity", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
                    receiptId: rid, conversationId: synConv, messageId: synMsg,
                    expectedFullSha256: AXTreeReader.sha256Hex(text + "尾"), expectedSha256: digest,
                    expectedTextLen: text.count, expectedTopSha256: digest, expectedParagraphLengths: [42, 0, tail.count],
                    claimDir: tmpClaimDir, claimToken: token, reauthorizedFocusAbort: approval,
                    reauthorizedStartCaret: start && token != "ANOTHER", visitInBackground: scenario == "start_visit")
            }
            let ordinary = authorized("ANOTHER", nil)
            if start {
                precondition(authorized("NO-PROOF", nil).detail == "retract_focus_abort_proof_invalid")
            }
            let r = authorized("REVIEWED", scenario == "wrong_proof" ? digest : proof)
            let acceptedStart = scenario == "start_ok" || scenario == "start_no_value"
            if scenario.hasPrefix("start_") && !acceptedStart {
                precondition(!FileManager.default.fileExists(atPath: extra.path))
            }
            let noReplay = !FileManager.default.fileExists(atPath: extra.path)
                || authorized("NEW-TOKEN", proof).detail == "preflight_retract_already_consumed"
            let passed = scenario == "document" || acceptedStart
                ? (r.ok && r.verifiedEmpty && r.selectionVerified && SimEnv.pidDeleteCount == 1)
                : (!r.ok && !r.deleted && SimEnv.pidDeleteCount == 0 && area.value == text && SimEnv.selectCount == 0)
            expect("prepared_focus_retry_" + scenario,
                   ordinary.detail == "preflight_retract_already_consumed" && passed && noReplay &&
                   (try? Data(contentsOf: original)) == bytes, r.detail)
        }
        do {
            let body = prefix + "其余内容和足够多的分块对照文字。"
            let (app, _, _, ta) = makeWebRig(proseMirror: true)
            SimEnv.reset(app)
            configure(.sky, ta)
            var received = [String]()
            var written = ""
            func appendFragment(_ part: String) {
                written += part
                ta.value = written
                if written.count > 44 { groupedRig(ta, header, String(written.dropFirst(44))) }
            }
            SimEnv.onSkylightChunk = { appendFragment($0) }
            SimEnv.onSkylightShiftReturn = { appendFragment("\n") }
            SimEnv.onSkylightReturn = { received.append(written); ta.value = ""; ta.children.removeAll() }
            let r = AXTreeReader.backgroundSend(appName: "Antigravity", pid: 1, windowTitle: nil,
                sessionTitle: "TargetSession", text: body, allowFlash: false)
            expect("prepared_group_submit_once", received == [body] && SimEnv.skylightReturnCount == 1 &&
                   SimEnv.pidReturnCount == 0 && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0,
                   r.detail ?? "no_result")
        }

        // 5a) dry-run 只读验证通过，不建租约、0 点击、0 选择、0 删除
        let (_, _, taDry) = setupResidueRig()
        let rDry = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-aabbccddeeff", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-DRY-1", dryRun: true, requireBackground: true
        )
        let dryOk = rDry.ok && rDry.state == "dry_run_ready" && rDry.detail == "dry_run_retract_ready" && !rDry.deleted
            && !FileManager.default.fileExists(atPath: tmpClaimDir + "/send-aabbccddeeff.json")
            && taDry.value == expectedTop111 && SimEnv.skyClickCount == 0 && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 5b) 后台单次精确撤回（Cmd+A + 真实选区核验）成功并确认空；同失败单换不同 claimToken 重放仍必拒且 0 删除！
        let (_, _, taExec) = setupResidueRig()
        let rExec = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-aabbccddeeff", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-TOKEN-1", dryRun: false, requireBackground: true
        )
        let execOk = rExec.ok && rExec.state == "retracted_verified_empty" && rExec.deleted && rExec.verifiedEmpty
            && rExec.selectionVerified && !rExec.focusStolen
            && (taExec.value ?? "").isEmpty && taExec.children.isEmpty
            && SimEnv.selectCount == 1 && SimEnv.pidDeleteCount == 1
            && FileManager.default.fileExists(atPath: tmpClaimDir + "/send-aabbccddeeff.json")

        // 恢复内容后换不同 token 再次调用同一失败单 -> 必拒 preflight_retract_already_consumed，0 删除！
        taExec.value = expectedTop111
        let rDup = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-aabbccddeeff", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-DIFFERENT-TOKEN", dryRun: false, requireBackground: true
        )
        let dupBlocked = !rDup.ok && rDup.detail == "preflight_retract_already_consumed" && !rDup.deleted
            && SimEnv.selectCount == 1 && SimEnv.pidDeleteCount == 1

        // 5b2) 支持 AXSelectedTextRange 直接设范围时无需发 Cmd+A 即可通过选区核验并删除
        let (_, _, taRange) = setupResidueRig(wireCmdASelect: false, rangeSettable: true)
        let rRange = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-111111111111", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-RANGE-1", dryRun: false, requireBackground: true
        )
        let rangeExecOk = rRange.ok && rRange.deleted && rRange.verifiedEmpty && rRange.selectionVerified
            && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 1 && (taRange.value ?? "").isEmpty

        // 5c) 已被用户清空 -> already_empty_zero_delete，0 删除、不占用新租约
        let (_, _, _) = setupResidueRig(topVal: "", paras: [])
        let rEmpty = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-222222222222", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-EMPTY", dryRun: false, requireBackground: true
        )
        let emptyOk = rEmpty.ok && rEmpty.alreadyEmpty && !rEmpty.deleted && rEmpty.verifiedEmpty
            && !FileManager.default.fileExists(atPath: tmpClaimDir + "/send-222222222222.json")
            && SimEnv.skyClickCount == 0 && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 5d) 前台必拒（0 点击、0 选择、0 删除）
        let (_, _, _) = setupResidueRig(inBg: false)
        let rFg = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-333333333333", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-FG", dryRun: false, requireBackground: true
        )
        let fgBlocked = !rFg.ok && rFg.detail == "preflight_target_in_foreground" && !rFg.deleted
            && SimEnv.skyClickCount == 0 && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 5e) 两个可用正文框 -> 绝不按 score 挑框，直接 preflight_multiple_composers（0 点击、0 选择、0 删除）
        let (_, winTwo, _) = setupResidueRig()
        let secondTa = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 400, y: 500, width: 600, height: 80))
        winTwo.add(secondTa)
        let rTwo = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-444444444444", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-TWO", dryRun: false, requireBackground: true
        )
        let twoComposersBlocked = !rTwo.ok && rTwo.detail == "preflight_multiple_composers"
            && rTwo.composerCandidateCount == 2 && !rTwo.deleted
            && SimEnv.skyClickCount == 0 && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 5f) 焦点查询失败（kAXFocusedUIElementAttribute 返回 failure）-> 严格失败闭锁，0 选择、0 删除！
        let (appFocFail, _, _) = setupResidueRig()
        appFocFail.focusedQueryFails = true
        let rFocFail = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-555555555555", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-FOCFAIL", dryRun: false, requireBackground: true
        )
        let focFailBlocked = !rFocFail.ok && rFocFail.detail == "retract_aborted_focus_changed"
            && !rFocFail.deleted && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 5g) 选择事件丢失（Cmd+A 投出但 AXSelectedText 仍为空）-> 严禁发删除！
        let (_, _, taDrop) = setupResidueRig(wireCmdASelect: false)
        let rSelDrop = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-666666666666", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-SELDROP", dryRun: false, requireBackground: true
        )
        let selDropBlocked = !rSelDrop.ok && rSelDrop.detail.hasPrefix("retract_aborted_selection_unverified:")
            && !rSelDrop.deleted && !rSelDrop.selectionVerified && taDrop.value == expectedTop111
            && SimEnv.selectCount == 1 && SimEnv.pidDeleteCount == 0

        // 5h) 只选中末段（16 字）或用户改选（location > 0）-> 严禁发删除！
        let (_, _, taPartial) = setupResidueRig(wireCmdASelect: false)
        SimEnv.onSelect = {
            taPartial.selectedText = p2
            taPartial.selectedRange = CFRange(location: 95, length: p2.utf16.count)
        }
        let rPartialSel = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-777777777777", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-PARTSEL", dryRun: false, requireBackground: true
        )
        let partialSelBlocked = !rPartialSel.ok && rPartialSel.detail.hasPrefix("retract_aborted_selection_unverified:")
            && !rPartialSel.deleted && taPartial.value == expectedTop111 && SimEnv.pidDeleteCount == 0

        // 5i) CR/LF 原始字节差异（\r\n 绝不做归一化替代原内容比对）：单侧 \r\n 判投影矛盾、双侧 \r\n 判原始字节/长度不匹配，均 0 点击、0 删除！
        let (_, _, _) = setupResidueRig(topVal: p0 + "\r\n" + p2, paras: [p0, "", p2])
        let rCrLf1 = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-888888888888", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-CRLF1", dryRun: false, requireBackground: true
        )
        let (_, _, _) = setupResidueRig(topVal: p0 + "\r\n" + p2, paras: [p0 + "\r", "", p2])
        let rCrLf2 = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-888888888889", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-CRLF2", dryRun: false, requireBackground: true
        )
        let crLfBlocked = !rCrLf1.ok && rCrLf1.detail.hasPrefix("preflight_retract_projection_contradiction:")
            && !rCrLf1.deleted && !rCrLf2.ok && rCrLf2.detail.hasPrefix("preflight_retract_mismatch:")
            && !rCrLf2.deleted && SimEnv.skyClickCount == 0 && SimEnv.pidDeleteCount == 0

        // 5j) 错会话、含附件、改一字、投影矛盾、段落结构不符均 0 点击、0 删除
        let (_, _, _) = setupResidueRig()
        let rWrongSess = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "OtherSession",
            receiptId: "send-999999999991", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-WS", dryRun: false, requireBackground: true
        )
        let (_, _, taAtt) = setupResidueRig()
        taAtt.add(AXUIElement(role: "AXImage", desc: "attachment"))
        let rAtt = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-999999999992", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-ATT", dryRun: false, requireBackground: true
        )
        let editedP2 = "1. 三项结构校验样本（合成 -"
        let (_, _, _) = setupResidueRig(topVal: p0 + "\n" + editedP2, paras: [p0, "", editedP2])
        let rEdit = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-999999999993", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-EDIT", dryRun: false, requireBackground: true
        )
        let (_, _, _) = setupResidueRig(topVal: "A\n\nB\nC", paras: ["A", "B", "", "", "C"])
        let rContra = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-999999999994", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-CON", dryRun: false, requireBackground: true
        )
        let (_, _, _) = setupResidueRig(topVal: expectedTop111, paras: [p0, p2])
        let rPara = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-999999999995", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-PARA", dryRun: false, requireBackground: true
        )
        let miscBlocked = (!rWrongSess.ok && rWrongSess.detail == "preflight_session_not_matched")
            && (!rAtt.ok && rAtt.detail == "preflight_draft_has_attachments")
            && (!rEdit.ok && rEdit.detail.hasPrefix("preflight_retract_mismatch:"))
            && (!rContra.ok && rContra.detail.hasPrefix("preflight_retract_projection_contradiction:"))
            && (!rPara.ok && rPara.detail.hasPrefix("preflight_retract_mismatch:"))

        // 5k) 点击前后台预检失效（focusWindowWithoutRaise 后睡 80ms 期间用户切前台）-> 连点击和选择都停手！
        let (_, _, taBeforeClick) = setupResidueRig()
        var sleepCount = 0
        SimEnv.onSleep = { _ in
            sleepCount += 1
            if sleepCount == 1 {
                NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
            }
        }
        let rBeforeClick = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-aaaaaaaaaaaa", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-PRECLK", dryRun: false, requireBackground: true
        )
        let preClickBlocked = !rBeforeClick.ok && rBeforeClick.detail == "retract_aborted_user_took_foreground"
            && !rBeforeClick.deleted && taBeforeClick.value == expectedTop111
            && SimEnv.skyClickCount == 0 && SimEnv.selectCount == 0 && SimEnv.pidDeleteCount == 0

        // 5l) 选完后、删前一瞬间用户切入前台（beforePost 拦截）-> 0 删除、保留原文
        let (_, _, taTakeover) = setupResidueRig()
        SimEnv.onSelect = {
            taTakeover.selectedText = expectedTop111
            taTakeover.selectedRange = CFRange(location: 0, length: expectedTop111.utf16.count)
            NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
        }
        let rTake = AXTreeReader.retractExactResidue(
            appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "TargetSession",
            receiptId: "send-bbbbbbbbbbbb", conversationId: synConv, messageId: synMsg,
            expectedFullSha256: shaFull, expectedSha256: sha112, expectedTextLen: 112,
            expectedTopSha256: shaTop111, expectedParagraphLengths: [94, 0, 16],
            claimDir: tmpClaimDir, claimToken: "SYN-TAKE", dryRun: false, requireBackground: true
        )
        let takeoverBlocked = !rTake.ok && rTake.detail == "retract_aborted_user_took_foreground"
            && !rTake.deleted && taTakeover.value == expectedTop111 && SimEnv.pidDeleteCount == 0

        expect("r16f_2_protected_exact_retract_positive_and_all_negative_controls",
               dryOk && execOk && dupBlocked && rangeExecOk && emptyOk && fgBlocked
               && twoComposersBlocked && focFailBlocked && selDropBlocked && partialSelBlocked
               && crLfBlocked && miscBlocked && preClickBlocked && takeoverBlocked,
               "dry=\(dryOk) exec=\(execOk) dup=\(dupBlocked) rng=\(rangeExecOk) empty=\(emptyOk) fg=\(fgBlocked) two=\(twoComposersBlocked) foc=\(focFailBlocked) drop=\(selDropBlocked) part=\(partialSelBlocked) crlf=\(crLfBlocked) misc=\(miscBlocked) preClk=\(preClickBlocked) take=\(takeoverBlocked)")
    }
}

runR16RichTextAuthorizationTests()

// =========================================================================
// R17 真实宿主差异回归：双页面隐藏 AXWebArea 预算耗尽防误报 + [42,0,16] 单 AXGroup 两 AXStaticText + AXWebArea 焦点 + 0,0 光标 AXSelectedText=noValue/AXStringForRange + 长会话异步回读
// =========================================================================
private func runR17RealHostDiscrepancyRegressionTests() {
    // R17-1: 双页面隐藏/离屏 AXWebArea 含 >26000 节点时不得耗尽 25000 预算误报 no_composer_found；真无输入框时仍严格报 no_composer_found
    do {
        func buildDualPageApp(includeVisibleComposer: Bool) -> (AXUIElement, AXUIElement, AXUIElement?, AXUIElement, AXUIElement) {
            let app = AXUIElement(role: "AXApplication")
            let win = AXUIElement(role: "AXWindow", title: "DualPageTarget - Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
            let activeWeb = AXUIElement(role: "AXWebArea", title: "DualPageTarget", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
            var visibleTa: AXUIElement? = nil
            if includeVisibleComposer {
                let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
                ta.domClasses = ["ProseMirror"]
                activeWeb.add(ta)
                visibleTa = ta
            }
            // 注意遍历是 childrenOf(elem).reversed()，把失活的大 AXWebArea 挂在末尾以便 reversed() 最先访问（复现旧版预算耗尽！）
            let zeroWeb = AXUIElement(role: "AXWebArea", title: "HiddenTab", frame: RectDTO(x: 0, y: 0, width: 0, height: 0))
            let offscreenWeb = AXUIElement(role: "AXWebArea", title: "OffscreenTab", frame: RectDTO(x: -9999, y: 0, width: 800, height: 600))
            for i in 0..<13000 {
                zeroWeb.add(AXUIElement(role: "AXStaticText", value: "z\(i)", frame: RectDTO(x: 0, y: 0, width: 0, height: 0)))
                offscreenWeb.add(AXUIElement(role: "AXStaticText", value: "o\(i)", frame: RectDTO(x: -9999, y: 0, width: 100, height: 20)))
            }
            win.add(activeWeb)
            win.add(zeroWeb)
            win.add(offscreenWeb)
            app.windows = [win]
            return (app, win, visibleTa, zeroWeb, offscreenWeb)
        }

        let (appOk, winOk, taOkOpt, zeroW, offW) = buildDualPageApp(includeVisibleComposer: true)
        let taOk = taOkOpt!
        let wf = RectDTO(x: 0, y: 0, width: 1200, height: 800)
        let prunePredicateOk = AXTreeReader.isInactiveHiddenWebArea(zeroW, role: "AXWebArea", windowFrame: wf)
            && AXTreeReader.isInactiveHiddenWebArea(offW, role: "AXWebArea", windowFrame: wf)
            && !AXTreeReader.isInactiveHiddenWebArea(winOk.children[0], role: "AXWebArea", windowFrame: wf)

        SimEnv.reset(appOk)
        configure(.sky, taOk)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        var buf = ""
        var submitted: [String] = []
        SimEnv.onSkylightChunk = { buf += $0 }
        SimEnv.onSkylightShiftReturn = { buf += "\n" }
        SimEnv.onSkylightReturn = { submitted.append(buf); buf = "" }
        SimEnv.onReadValue = { elem in elem === taOk ? buf : nil }

        let sendRes = AXTreeReader.backgroundSend(
            appName: "Antigravity", pid: 1, windowTitle: "DualPageTarget", sessionTitle: "DualPageTarget",
            text: "双页面裁剪回归\n\n   - 正常送达", allowFlash: false, noSubmit: false
        )
        let sendOk = sendRes.detail == "submit_unconfirmed_skylight_cleared"
            && submitted == ["双页面裁剪回归\n\n   - 正常送达"]
            && SimEnv.focusCalls == 0

        // 真无输入框负例：即使剪除隐藏 WebArea，活动页真无输入框仍必须报 no_composer_found
        let (appNoComp, _, _, _, _) = buildDualPageApp(includeVisibleComposer: false)
        SimEnv.reset(appNoComp)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let missRes = AXTreeReader.backgroundSend(
            appName: "Antigravity", pid: 1, windowTitle: "DualPageTarget", sessionTitle: "DualPageTarget",
            text: "must-fail", allowFlash: false, noSubmit: false
        )
        let missOk = !missRes.ok && missRes.detail == "no_composer_found" && SimEnv.skylightChunkCount == 0

        expect("r17_1_dual_page_hidden_webarea_does_not_exhaust_budget_and_real_missing_composer_blocks",
               prunePredicateOk && sendOk && missOk,
               "prune=\(prunePredicateOk) send=\(sendRes.detail ?? "") miss=\(missRes.detail ?? "")")
    }

    // R17-2: 补足 prepared_focus_retry_start_* 未单独覆盖的两条真实宿主差异：
    //   (a) dryRun=true 在焦点停于 AXWebArea + 0,0 起始光标 + AXSelectedText=.noValue 下通过 AXStringForRange 只读核验且不落盘租约，1 字偏差立即拦截；
    //   (b) 长会话 2 次读滞后下 8 字与 70 字多行三空格缩进正常收敛提交。
    do {
        let tmpClaimDir = "/tmp/synapse-r17-claims-\(ProcessInfo.processInfo.processIdentifier)-\(UUID().uuidString.prefix(6))"
        try? FileManager.default.createDirectory(atPath: tmpClaimDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(atPath: tmpClaimDir) }

        let rid = String(repeating: "d", count: 32)
        let p0 = "[synapse:\(rid)]"
        let p2 = String(repeating: "字", count: 16)
        let prefix60 = "\(p0)\n\n\(p2)"
        let fullText = prefix60 + "尾"
        let shaPrefix = AXTreeReader.sha256Hex(prefix60)
        let shaFull = AXTreeReader.sha256Hex(fullText)
        let convId = "conv-r171234567890abc"
        let msgId = "msg-r171234567890abc"

        func buildSingleGroupRemountRig(rangeTextOverride: String? = nil) -> (AXUIElement, AXUIElement) {
            let app = AXUIElement(role: "AXApplication")
            let win = AXUIElement(role: "AXWindow", title: "RemountTarget - Antigravity", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
            let web = AXUIElement(role: "AXWebArea", title: "RemountTarget", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
            let ta = AXUIElement(role: "AXTextArea", value: prefix60, frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
            ta.domClasses = ["ProseMirror"]
            let grp = AXUIElement(role: "AXGroup")
            grp.add(AXUIElement(role: "AXStaticText", value: p0))
            grp.add(AXUIElement(role: "AXStaticText", value: p2))
            ta.add(grp)
            ta.selectedText = nil
            ta.selectedTextUnreadable = false
            ta.selectedRange = CFRange(location: 0, length: 0)
            ta.numberOfCharacters = prefix60.utf16.count
            ta.onReadRange = { rng in
                if let ov = rangeTextOverride { return ov }
                let cur = ta.value ?? ""
                let units = Array(cur.utf16)
                let lo = max(0, min(rng.location, units.count))
                let hi = max(lo, min(rng.location + rng.length, units.count))
                return String(decoding: units[lo..<hi], as: UTF16.self)
            }
            web.add(ta); win.add(web); app.windows = [win]
            app.focusedElement = web
            SimEnv.reset(app)
            configure(.sky, ta)
            NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
            return (app, ta)
        }

        let abortedObj: [String: Any] = [
            "version": 2, "state": "aborted_before_delete", "detail": "retract_aborted_focus_changed",
            "receiptId": rid, "conversationId": convId, "messageId": msgId,
            "expectedSha256": shaPrefix, "claimToken": "R17-PRIOR-0",
            "deleted": false, "verifiedEmpty": false, "selectionVerified": false, "targetInBackground": true,
        ]
        let abortedData = try! JSONSerialization.data(withJSONObject: abortedObj)
        let abortedFile = URL(fileURLWithPath: tmpClaimDir).appendingPathComponent("\(rid).json")
        try! abortedData.write(to: abortedFile)
        try! FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: abortedFile.path)
        let focusProof = AXTreeReader.sha256Hex(String(decoding: abortedData, as: UTF8.self))
        let retryFile = URL(fileURLWithPath: tmpClaimDir).appendingPathComponent("\(rid).focus-retry.json")

        let (_, taDry) = buildSingleGroupRemountRig()
        let rDry = AXTreeReader.retractExactResidue(
            appName: "Antigravity", pid: 1, windowTitle: "RemountTarget", sessionTitle: "RemountTarget",
            receiptId: rid, conversationId: convId, messageId: msgId,
            expectedFullSha256: shaFull, expectedSha256: shaPrefix, expectedTextLen: 60,
            expectedTopSha256: shaPrefix, expectedParagraphLengths: [42, 0, 16],
            claimDir: tmpClaimDir, claimToken: "R17-DRY-1",
            reauthorizedFocusAbort: focusProof, reauthorizedStartCaret: true,
            dryRun: true, requireBackground: true
        )
        let dryOk = rDry.ok && rDry.detail == "dry_run_retract_ready"
            && (rDry.focusedElementMatchesComposer == false)
            && rDry.observedParagraphLengths == [42, 0, 16] && rDry.observedSelectedRange == "0,0"
            && !FileManager.default.fileExists(atPath: retryFile.path)
            && taDry.value == prefix60 && SimEnv.pidDeleteCount == 0

        let (_, taBadRng) = buildSingleGroupRemountRig(rangeTextOverride: prefix60.dropLast() + "错")
        let rBadRng = AXTreeReader.retractExactResidue(
            appName: "Antigravity", pid: 1, windowTitle: "RemountTarget", sessionTitle: "RemountTarget",
            receiptId: rid, conversationId: convId, messageId: msgId,
            expectedFullSha256: shaFull, expectedSha256: shaPrefix, expectedTextLen: 60,
            expectedTopSha256: shaPrefix, expectedParagraphLengths: [42, 0, 16],
            claimDir: tmpClaimDir, claimToken: "R17-BADRNG",
            reauthorizedFocusAbort: focusProof, reauthorizedStartCaret: true,
            dryRun: true, requireBackground: true
        )
        let badRangeBlocked = !rBadRng.ok && rBadRng.detail.hasPrefix("retract_aborted_") && taBadRng.value == prefix60 && SimEnv.pidDeleteCount == 0

        var asyncOk = true
        for sample in ["八字异步回读样本", "七十字符长会话异步回读样本，包含空段与缩进：\n\n1. 首项\n   - 明细甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥春夏秋冬东西南北风霜"] {
            let app = AXUIElement(role: "AXApplication")
            let win = AXUIElement(role: "AXWindow", title: "ChatGPT", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
            let web = AXUIElement(role: "AXWebArea", title: "LongAsyncSession", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
            let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
            ta.domClasses = ["ProseMirror"]
            web.add(ta); win.add(web); app.windows = [win]
            SimEnv.reset(app)
            configure(.sky, ta)
            NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
            var history: [String] = [""]
            var readsAtLatest = 0
            var submitted: [String] = []
            SimEnv.onSkylightChunk = { ch in history.append((history.last ?? "") + ch); readsAtLatest = 0 }
            SimEnv.onSkylightShiftReturn = { history.append((history.last ?? "") + "\n"); readsAtLatest = 0 }
            SimEnv.onSkylightReturn = { submitted.append(history.last ?? ""); history = [""]; readsAtLatest = 99 }
            SimEnv.onReadValue = { elem in
                guard elem === ta else { return nil }
                readsAtLatest += 1
                if readsAtLatest <= 2 && history.count >= 2 {
                    return history[max(0, history.count - 2)]
                }
                return history.last ?? ""
            }
            let r = AXTreeReader.backgroundSend(
                appName: "ChatGPT", pid: 1, windowTitle: nil, sessionTitle: "LongAsyncSession",
                text: sample, allowFlash: false, noSubmit: false
            )
            if r.detail != "submit_unconfirmed_skylight_cleared" || submitted != [sample] || SimEnv.focusCalls != 0 {
                asyncOk = false
            }
        }

        expect("r17_2_remount_dryrun_axwebarea_novalue_and_long_session_async_lag",
               dryOk && badRangeBlocked && asyncOk,
               "dry=\(dryOk) badRng=\(badRangeBlocked) async=\(asyncOk) dryDet=\(rDry.detail)")
    }
}

runR17RealHostDiscrepancyRegressionTests()

// 同一个真实提交动作后只有稳定清空能留下本方证明。绝不通过补发或删除来获取证明。
private func runPostSubmitChecks() {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try! FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    for scenario in ["slow", "replacement", "transient_empty", "unreadable", "cancelled", "takeover",
                     "late_edit", "late_selection", "never_cleared", "cleanup_partial_selection"] {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "ChatGPT", frame: RectDTO(x: 0, y: 0, width: 1200, height: 800))
        let ta = AXUIElement(role: "AXTextArea", value: "", frame: RectDTO(x: 420, y: 700, width: 640, height: 60))
        ta.domClasses = ["ProseMirror"]
        ta.selectedRange = CFRange(location: 0, length: 0)
        win.add(ta); app.windows = [win]
        SimEnv.reset(app); configure(.sky, ta)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let payload = String(repeating: "文", count: 1007)
        let proof = dir.appendingPathComponent("submit-proof-att-\(scenario).json")
        var elapsed = 0, reads = 0
        var arming = false
        var submitted: [String] = []
        SimEnv.onSkylightChunk = { chunk in
            ta.value = (ta.value ?? "") + chunk
            ta.selectedRange = CFRange(location: ta.value!.utf16.count, length: 0)
        }
        SimEnv.onKeyCreated = { key in
            if key == 36 && submitted.isEmpty { arming = true }
        }
        SimEnv.onReadValue = { node in
            guard node === ta else { return nil }
            let old = ta.value
            if arming && submitted.isEmpty {
                if scenario == "late_edit" { ta.value = "user-draft" }
                if scenario == "late_selection" { ta.selectedRange = CFRange(location: 1, length: 1) }
            }
            if !submitted.isEmpty {
                reads += 1
                if scenario == "transient_empty" { return reads == 1 ? "" : "user-draft" }
            }
            return old
        }
        SimEnv.onSelect = { ta.selectedRange = CFRange(location: 2, length: 1) }
        SimEnv.onSkylightReturn = { submitted.append(ta.value ?? "") }
        SimEnv.onSleep = { delay in
            guard !submitted.isEmpty else { return }
            elapsed += Int(delay)
            if scenario == "slow" && elapsed >= 1_600_000 { ta.value = "" }
            if scenario == "replacement" { ta.value = reads == 0 ? "user-draft" : "" }
            if scenario == "unreadable" { ta.valueUnreadable = elapsed < 250_000; ta.value = "" }
            if scenario == "takeover" { NSWorkspace.shared.frontmostApplication = NSRunningApplication(1); ta.value = "" }
            if scenario == "cancelled" { ta.value = "" }
        }
        let cleanup = scenario == "cleanup_partial_selection"
        let r = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: "ChatGPT", text: payload,
            noSubmit: cleanup, shouldCancel: { scenario == "cancelled" && !submitted.isEmpty },
            attemptId: "att-" + scenario, submitProofFile: proof.path
        ).actionResult
        let saved = FileManager.default.fileExists(atPath: proof.path)
        let noSend = scenario.hasPrefix("late_") || cleanup
        let ok = scenario == "slow"
            ? (r.detail == "submit_unconfirmed_skylight_cleared" && saved && elapsed >= 1_600_000)
            : (noSend ? !saved : (!saved && r.detail == "submit_unconfirmed" && r.readbackFailure != nil))
        expect("r18_submit_" + scenario, ok && submitted == (noSend ? [] : [payload])
               && SimEnv.pidDeleteCount == 0 && SimEnv.focusCalls == 0 && SimEnv.clipboardWrites == 0
               && (!cleanup || (SimEnv.selectCount == 1 && ta.value == payload))
               && (scenario != "late_edit" || ta.value == "user-draft"),
               "detail=\(r.detail ?? "") attempts=\(submitted.count) proof=\(saved) delay=\(elapsed)")
    }
}
runPostSubmitChecks()

// 真实后台提交后 AXFocused 会先于清空变化。只在原文档里核实本次编辑器，不能改写或再发一次。
private func runBackgroundBlurChecks() {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try! FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let redrawCases = ["rebuilding_paragraphs", "redraw_edit", "redraw_takeover", "redraw_foreign"]
    let allowed = ["blur_47", "redraw_1007", "refocus", "web_focus", "rebuilding_paragraphs", "turn_match"]
    for scenario in allowed + ["turn_missing", "turn_wrong", "turn_duplicate", "turn_draft", "turn_replaced",
                               "turn_old_list", "turn_other_focus", "turn_same_node", "turn_user_takeover",
                               "before_return", "unbound", "new_focus", "no_focus", "ax_failure", "other_editor", "other_web",
                               "detached", "same_id_remount", "remount_no_id", "redraw_edit", "redraw_takeover", "redraw_foreign", "unchanged_conflict", "second_remount", "changed_id", "another_window",
                               "changed_session", "user_draft", "transient_empty", "unreadable",
                               "attachment", "foreground", "late_foreground", "late_edit", "late_attachment", "cancelled", "never_cleared"] {
        let app = AXUIElement(role: "AXApplication")
        let win = AXUIElement(role: "AXWindow", title: "ChatGPT")
        let web = AXUIElement(role: "AXWebArea", title: "TargetSession")
        let box = AXUIElement(role: "AXGroup")
        func editor() -> AXUIElement {
            let input = AXUIElement(role: "AXTextArea", value: "\n", frame: RectDTO(x: 200, y: 700, width: 680, height: 60))
            input.domClasses = ["ProseMirror"]
            input.domIdentifier = scenario == "remount_no_id" ? nil : "prompt-textarea"
            return input
        }
        let original = editor()
        var live = original
        box.add(original); web.add(box); win.add(web); app.windows = [win]
        SimEnv.reset(app); configure(.sky, original)
        NSWorkspace.shared.frontmostApplication = NSRunningApplication(999)
        let turnCase = scenario.hasPrefix("turn_")
        let payload = (turnCase || redrawCases.contains(scenario) || scenario == "redraw_1007")
            ? (["header", ""] + (1...11).map { ($0 % 3 == 1 ? "1. " : "   - ") + String(repeating: "x", count: 85) })
                .joined(separator: "\n").padding(toLength: 1007, withPad: "x", startingAt: 0)
            : String(repeating: "x", count: 47)
        let history = AXUIElement(role: "AXGroup")
        func appendTurn(_ text: String) {
            history.add(AXUIElement(role: "AXHeading", title: "你说："))
            let group = AXUIElement(role: "AXGroup")
            let body = AXUIElement(role: "AXGroup")
            for part in text.components(separatedBy: "\n") {
                body.add(AXUIElement(role: "AXStaticText", value: part.isEmpty ? "\n" : part))
            }
            group.add(body)
            group.add(AXUIElement(role: "AXButton", title: "显示更多"))
            history.add(group)
        }
        if turnCase { web.add(history); appendTurn(payload) }
        let proof = dir.appendingPathComponent("submit-proof-att-\(scenario).json")
        var sent: [String] = [], steps = 0, emptyReads = 0
        var buf = ""
        SimEnv.onSkylightChunk = { buf += $0; original.value = buf }
        SimEnv.onSkylightShiftReturn = { buf += "\n"; original.value = buf }
        SimEnv.onKeyCreated = { key in
            if key == 36 && scenario == "before_return" { original.focused = false; app.focusedElement = web }
        }
        SimEnv.onSkylightReturn = {
            sent.append(buf)
            original.focused = false
            web.focused = scenario != "no_focus"
            app.focusedElementHasNoValue = true
            if scenario == "web_focus" { app.focusedElement = web; app.focusedElementHasNoValue = false }
            if scenario == "ax_failure" { app.focusedQueryFails = true }
        }
        SimEnv.onReadValue = { node in
            if steps == 1 && node === live.children.first && redrawCases.contains(scenario) {
                // 跨进程查询时只剩第一段可读。分别模拟整树重绘、同一时刻改稿、焦点转移和出现他人文字。
                live.children.removeAll()
                live.add(AXUIElement(role: "AXStaticText", value: payload))
                if scenario == "redraw_edit" { live.value = "new-draft" }
                if scenario == "redraw_takeover" { web.focused = false }
                return scenario == "redraw_foreign" ? "new-draft" : "header"
            }
            guard !sent.isEmpty, node === live else { return nil }
            let observed = node.value
            if observed == "\n" || observed == "" { emptyReads += 1 }
            if emptyReads == 2 {
                if scenario == "late_foreground" { NSWorkspace.shared.frontmostApplication = NSRunningApplication(1) }
                if scenario == "late_edit" { node.value = "new-draft" }
                if scenario == "late_attachment" { box.add(AXUIElement(role: "AXImage")) }
            }
            return observed
        }
        SimEnv.onSleep = { delay in
            guard !sent.isEmpty else { return }
            if redrawCases.contains(scenario) || scenario == "unchanged_conflict" {
                if delay >= 40_000 {
                    live.children.removeAll()
                    if steps == 0 {
                        live.add(AXUIElement(role: "AXStaticText", value: scenario == "unchanged_conflict" ? "new-draft" : payload))
                        steps += 1
                        return
                    }
                }
            }
            guard delay >= 40_000 else { return }
            steps += 1
            if turnCase {
                if steps == 1 {
                    original.valueUnreadable = true
                    if scenario != "turn_same_node" {
                        box.children.removeAll(); original.parent = nil
                        live = editor(); box.add(live)
                    }
                    if scenario == "turn_old_list" { history.children.removeAll(); appendTurn(payload) }
                    if scenario != "turn_missing" { appendTurn(scenario == "turn_wrong" ? payload + "!" : payload) }
                    if scenario == "turn_duplicate" { appendTurn(payload) }
                    if scenario == "turn_draft" { live.value = "new-draft" }
                    if scenario == "turn_other_focus" { app.focusedElementHasNoValue = false; app.focusedElement = box }
                } else if scenario == "turn_replaced" {
                    box.children.removeAll(); live = editor(); box.add(live)
                } else if scenario == "turn_user_takeover" {
                    NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
                }
                return
            }
            if scenario == "never_cleared" { return }
            if scenario == "redraw_1007" && steps == 1 { return }
            live.value = "\n"
            if steps == 1 {
                switch scenario {
                case "new_focus":
                    let other = AXUIElement(role: "AXButton")
                    other.focused = true; box.add(other); app.focusedElement = other; app.focusedElementHasNoValue = false
                case "other_editor":
                    let other = editor()
                    other.focused = true; box.add(other)
                case "other_web":
                    let other = AXUIElement(role: "AXWebArea", title: "TargetSession")
                    other.focused = true; win.add(other); app.focusedElement = other; app.focusedElementHasNoValue = false
                case "detached": box.children.removeAll()
                case "same_id_remount", "remount_no_id":
                    box.children.removeAll(); original.parent = nil
                    live = editor(); live.focused = true; box.add(live); app.focusedElement = live; app.focusedElementHasNoValue = false; web.focused = false
                case "changed_id": original.domIdentifier = "different"
                case "another_window": app.windows.append(AXUIElement(role: "AXWindow", title: win.title))
                case "changed_session": web.title = "AnotherSession"
                case "user_draft": live.value = "new-draft"
                case "unreadable": live.valueUnreadable = true
                case "attachment": box.add(AXUIElement(role: "AXImage"))
                case "foreground": NSWorkspace.shared.frontmostApplication = NSRunningApplication(1)
                default: break
                }
            } else {
                switch scenario {
                case "refocus": live.focused = true; app.focusedElement = live; app.focusedElementHasNoValue = false; web.focused = false
                case "transient_empty": live.value = "new-draft"
                case "second_remount":
                    box.children.removeAll(); live.parent = nil
                    live = editor(); live.focused = true; box.add(live); app.focusedElement = live; app.focusedElementHasNoValue = false; web.focused = false
                default: break
                }
            }
        }
        let r = AXTreeReader.backgroundSendDetailed(
            appName: "ChatGPT", pid: 1, windowTitle: nil,
            sessionTitle: scenario == "unbound" ? nil : "TargetSession", text: payload,
            shouldCancel: { scenario == "cancelled" && steps > 0 },
            attemptId: "att-" + scenario, submitProofFile: proof.path
        ).actionResult
        let saved = FileManager.default.fileExists(atPath: proof.path)
        let accepted = allowed.contains(scenario)
        let preflight = scenario == "before_return"
        let submittedOnce = sent == (preflight ? [] : [payload]) && SimEnv.skylightReturnCount == sent.count
        let outcome: Bool
        if accepted {
            let evidence = (try? Data(contentsOf: proof)).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            outcome = r.detail == "submit_unconfirmed_skylight_cleared" && r.readbackFailure == nil
                && emptyReads >= 2 && steps >= 2 && evidence?["submitObserved"] as? Bool == true
                && evidence?["attemptId"] as? String == "att-" + scenario
                && evidence?["expectedSha256"] as? String == AXTreeReader.sha256Hex(payload)
                && evidence?["sessionTitle"] as? String == "TargetSession"
                && (evidence?["confirmation"] as? String == "appended_user_turn_and_empty_editor") == turnCase
        } else if preflight {
            outcome = !saved && r.detail == "write_unverified_focus_changed"
        } else {
            outcome = !saved && r.detail == "submit_unconfirmed" && r.readbackFailure?.phase == .afterSubmit
                && r.readbackFailure?.postedUTF16 == payload.utf16.count
                && (!["late_edit", "user_draft"].contains(scenario) || live.value == "new-draft")
        }
        expect("r19_blur_" + scenario, outcome && !r.ok && submittedOnce && SimEnv.pidReturnCount == 0
               && SimEnv.pidDeleteCount == 0 && SimEnv.selectCount == 0 && SimEnv.focusCalls == 0
               && SimEnv.clipboardReads == 0 && SimEnv.clipboardWrites == 0,
               "detail=\(r.detail ?? "") reason=\(r.readbackFailure?.cause ?? "") sent=\(sent.count) saved=\(saved) reads=\(emptyReads)")
    }
}
runBackgroundBlurChecks()
