#!/usr/bin/env python3
"""R15fix 富文本残文与长文投递专项回归测试（全隔离，零真实窗口/剪贴板/全局配置触碰）。

覆盖范围：
1. 原型 1007 字（脱敏同构，94 字 + 空行 + 32 字 = 128 边界，76 步分块）在 ChatGPT/ProseMirror
   AX 读回归一化（\\n\\n->\\n 折叠、尾 <br> 换行、NBSP U+00A0、零宽锚点、异步回显滞后、段落子节点树）
   下的修复前 128 字误报复现与修复后 1007 字完整投递验证；
2. 127 / 128 / 129 边界、中文多行空段、路径、符号、UTF-16 代理对与 ZWJ 表情跨块边界；
3. 真实覆盖、用户中途改稿/加空格/加 Tab/加回车/切入目标窗/插附件/切会话/失焦/真截断/NFC 篡改/
   内容消失/AX 不可读等全量反例（零提交、零盲删、零抢焦点、零碰剪贴板、用户草稿 100% 完好）；
4. 真实可控隔离本地 AppKit NSTextView + CoreGraphics CGEvent 管道测试（无焦点 .accessory 窗口，
   验证生产 buildTypingSteps + CGEvent UTF-16 + Shift+Return -> NSTextView -> ProseMirror 等价 AX 读回）；
5. 监控台失败分类与文案回归（编译真实 I18n.swift + SynapseStore.swift，确保 send-6e5ade88b906 类
   未提交残文绝不误标「待重试」，准确区分未提交残文、提交未知复核、写前不重试退避与写前可重试退避）。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESKTOP_SRC = ROOT / "native/Sources/DesktopActor.swift"
SKYLIGHT_SRC = ROOT / "native/Sources/SkyLightDriver.swift"
I18N_SRC = ROOT / "native/Sources/I18n.swift"
STORE_SRC = ROOT / "native/Sources/SynapseStore.swift"

# 严格脱敏同构 1007 字符夹具（与 send-6e5ade88b906 原文逐行字符数、UTF-16 单元数 1007、
# UTF-8 字节数 1533、11 行空段位置、76 步分块签名 100% 同构；零真实用户正文与本机路径）
SANITIZED_1007_TEXT = (
    "A01 甲乙丙丁戊己庚辛壬癸子 2 丑寅卯辰巳 abcd（午未申，efghijk_lmnopqrst_uvwx=yza_bcdefghij），"
    "酉戌亥春夏秋冬东西南 Bklmnop 北风霜。\n"
    "\n"
    "1. 雨雪：/Cqrst/u/vwxy/zabcdefg/hij/klmno-pqrstuv（wxyz@3a4b56c，山川 defghi/jklm@n78opq9 河 01 海星，辰日月甲乙）\n"
    "   - 2rs3456：DEF 丙丁戊己庚辛壬癸子 + 丑寅卯辰巳午未 tuvwxyz_abc_defgh_ijklmnopqr\n"
    "   - 78s90t1：申酉戌亥春 uvwxyza_bcdefg 夏秋冬东 + GHI 西南北风霜雨 hij/klm/nop（雪山 23 川河海星辰）\n"
    "   - 4567890：日月甲乙丙/丁戊己庚辛壬 qrstuvw_xyzabc\n"
    "   - d1e2f34：JKL 癸子丑寅卯辰 Mgh 巳午未申酉戌亥春夏秋（56 冬东西南）\n"
    "   - 7i8j90k：NOPQRS 北 lmno/pqrstuv-w1x.yz 风霜雨雪\n"
    "2. 山川：河海 23 星 T4U 56/78 VWXY；辰日月甲乙丙丁戊己庚辛 ZabcdAefghij.klm（Bnopq Crst Duvwxyz，"
    "EFG-901 abc2345d...，HIJ 67890，壬癸子丑，efghij.klmn KLM-123 寅卯）；辰 NOPQRS 巳午 opqrstu/vwx_y4z.ab "
    "未 567/890 TUVW（Xcdefg 123/456、申酉戌亥 789/012、Yhijk 春夏 34/56，7 秋冬 8 东西）。\n"
    "3. 南北风霜雨：lmnopqrst/uvw/xyzabcd-9e0f123/g45-hij/klmno-pqrst/uvwx-yzab/c67/ 雪山 defghi.jk、"
    "lmn-opqr.st/uvwx（川河海星辰日）、yzabcd-efghi.jklm（Z89 月甲乙丙丁戊 nopqrstu_vwxyza）、"
    "bcdefghi-jklmnopq.rstu、vwxyzabcdefg.hijk、lmnopq-rstuvwx.yzab。\n"
    "4. 己庚：辛壬癸 ABC 子丑寅卯辰巳午/DEF 未申酉戌亥春夏秋冬东西南北风霜；c01234d5 雨雪山川河海星辰日月甲乙丙丁戊 efgh 6789。"
)


def _section(source: str, start: str, end: str = "") -> str:
    first = source.index(start)
    return source[first:source.index(end, first) if end else None]


def _extract_prod_richtext_swift() -> str:
    desk = DESKTOP_SRC.read_text(encoding="utf-8")
    sky = SKYLIGHT_SRC.read_text(encoding="utf-8")

    # 抽取 SkyLightDriver.splitSafeUTF16Chunks 与 buildTypingSteps（纯 Foundation）
    sky_part = _section(sky, "    static func splitSafeUTF16Chunks(", "    /// 向目标进程定向发送单个安全 Unicode 块")
    # 抽取 DesktopActor 的富文本等价核验、失败分类、回读收敛与分块执行引擎（纯 Foundation）
    desk_part = _section(
        desk,
        "    // MARK: - 富文本输入框 AX 读回等价核验、长文分块节奏控制与未提交残文失败分类",
        "    private static let knownBundleIds:",
    )
    return (
        "import Foundation\n\n"
        "enum SkyLightDriver {\n"
        + sky_part
        + "}\n\n"
        "enum DesktopActor {\n"
        + desk_part
        + "}\n"
    )


ENGINE_TEST_MAIN = r'''
var failed = 0
var total = 0
var metrics: [String: Any] = [:]

func expect(_ name: String, _ cond: Bool, _ msg: String = "") {
    total += 1
    if cond {
        print("[PASS] \(name)")
    } else {
        print("[FAIL] \(name): \(msg)")
        failed += 1
    }
}

let fixture1007 = ProcessInfo.processInfo.environment["R15FIX_TEXT_1007"] ?? ""
precondition(fixture1007.count == 1007, "fixture must be 1007 chars")
precondition(fixture1007.utf16.count == 1007, "fixture must be 1007 UTF-16 units")
precondition(fixture1007.utf8.count == 1533, "fixture must be 1533 UTF-8 bytes")

// 构造可控富文本编辑器模拟器：区分真实写入缓冲（visualBuffer）与 AX 读回变换（readbackTransform）
final class RichTextEditorSim {
    var visualBuffer = ""
    var stepsHistory: [String] = []
    var postedChunks = 0
    var postedNewlines = 0
    var deleteCount = 0
    var submitCount = 0
    var submittedPayloads: [String] = []
    var focusStolen = false
    var clipboardTouched = false
    var contextIssueValue: String? = nil
    var preflightIssueValue: String? = nil
    var composerFocused = true
    var unreadable = false

    // AX 读回模型参数
    var collapseEmptyParagraph = false
    var appendTrailingBreak = false
    var convertLeadingAndTrailingSpacesToNBSP = false
    var injectZeroWidthAnchors = false
    var lagSteps = 0
    var settleExtraReadsBeforeFlush = 0
    var settleReadsCount = 0
    var transientGlitchStep: Int? = nil
    var glitchTriggered = false
    var overwriteMode = false
    var truncateAtChars: Int? = nil
    var userEditInjectAtStep: (step: Int, suffix: String)? = nil
    var userMidContextIssueAtStep: (step: Int, issue: String)? = nil
    var loseStateAtStep: Int? = nil
    var unreadableAtStep: Int? = nil

    func transformAXReadback(_ raw: String) -> String {
        var s = raw
        if let limit = truncateAtChars, s.count > limit {
            s = String(s.prefix(limit))
        }
        if collapseEmptyParagraph {
            while s.contains("\n\n") {
                s = s.replacingOccurrences(of: "\n\n", with: "\n")
            }
        }
        if convertLeadingAndTrailingSpacesToNBSP {
            let lines = s.components(separatedBy: "\n").map { line -> String in
                var chars = Array(line)
                var i = 0
                while i < chars.count && chars[i] == " " {
                    chars[i] = "\u{00A0}"
                    i += 1
                }
                if !chars.isEmpty && chars[chars.count - 1] == " " {
                    chars[chars.count - 1] = "\u{00A0}"
                }
                return String(chars)
            }
            s = lines.joined(separator: "\n")
        }
        if injectZeroWidthAnchors && !s.isEmpty {
            // 仅在文档极首/极尾注入编辑器光标锚点，绝不在正文行内或换行旁注入（行内零宽字符属于 R16 反例必拦项）
            s = "\u{200B}" + s + "\u{2060}"
        }
        if appendTrailingBreak && !s.isEmpty && s.contains("\n") && !s.hasSuffix("\n") {
            s += "\n"
        }
        return s
    }

    func readAX(inSettle: Bool = false) -> String? {
        if unreadable { return nil }
        if let lost = loseStateAtStep, stepsHistory.count >= lost {
            return ""
        }
        if let gs = transientGlitchStep, stepsHistory.count == gs && !glitchTriggered {
            glitchTriggered = true
            // 模拟 ProseMirror 段落重排瞬态快照（仅 1 次异常读回，下一次只读重读即恢复，绝不超前于 lagSteps）
            let visibleCount = max(0, stepsHistory.count - lagSteps)
            let base = stepsHistory.prefix(visibleCount).joined()
            return transformAXReadback(base) + "\n\n[TRANSIENT_RECONCILE]"
        }
        if inSettle && settleExtraReadsBeforeFlush > 0 {
            settleReadsCount += 1
            if settleReadsCount <= settleExtraReadsBeforeFlush {
                let partialCount = max(1, (stepsHistory.count * settleReadsCount) / (settleExtraReadsBeforeFlush + 1))
                return transformAXReadback(stepsHistory.prefix(partialCount).joined())
            }
        }
        if overwriteMode {
            return stepsHistory.last ?? ""
        }
        let visibleCount = max(0, stepsHistory.count - lagSteps)
        let rawVisible: String
        if lagSteps > 0 && !inSettle {
            rawVisible = stepsHistory.prefix(visibleCount).joined()
        } else {
            rawVisible = visualBuffer
        }
        return transformAXReadback(rawVisible)
    }

    func runDelivery(text: String, richText: Bool) -> (
        write: DesktopActor.ChunkedWriteOutcome,
        settle: DesktopActor.SettleReadbackOutcome?,
        finalDetail: String,
        submitted: Bool
    ) {
        let hooks = DesktopActor.ChunkedWriteHooks(
            preflight: { self.preflightIssueValue },
            contextIssueAfterWrite: { self.contextIssueValue },
            isComposerFocused: { self.composerFocused },
            readText: { _ in self.readAX(inSettle: false) },
            sendNewline: { auth in
                guard auth() else { return false }
                self.postedNewlines += 1
                self.visualBuffer += "\n"
                self.stepsHistory.append("\n")
                self.applyStepTriggers()
                return true
            },
            sendChunk: { chunk, auth in
                guard auth() else { return false }
                self.postedChunks += 1
                if self.overwriteMode {
                    self.visualBuffer = chunk
                } else {
                    self.visualBuffer += chunk
                }
                self.stepsHistory.append(chunk)
                self.applyStepTriggers()
                return true
            },
            sleepUs: { _ in }
        )

        let writeOut = DesktopActor.executeChunkedWriteAndVerify(
            expectedText: text,
            richText: richText,
            maxUTF16Units: 16,
            hooks: hooks
        )
        guard writeOut.ok else {
            return (writeOut, nil, writeOut.detail ?? "write_unverified_partial", false)
        }

        let settleOut = DesktopActor.settleRichTextReadback(
            expected: text,
            richText: richText,
            maxAttempts: 5,
            intervalUs: 60_000,
            authorizationTier: .submitAuthorization,
            writeEvidence: writeOut.evidence,
            readText: { self.readAX(inSettle: true) },
            contextIssue: { self.contextIssueValue },
            sleepUs: { _ in }
        )
        if settleOut.sawUnreadable || settleOut.value == nil {
            return (writeOut, settleOut, "write_unverified_unreadable", false)
        }
        if let issue = self.contextIssueValue {
            return (writeOut, settleOut, issue, false)
        }
        if (settleOut.value ?? "").isEmpty {
            return (writeOut, settleOut, (writeOut.sawText || settleOut.sawNonEmpty) ? "write_unverified_state_lost" : "write_unverified_empty", false)
        }
        guard settleOut.matched, let snapshot = settleOut.settledRawSnapshot else {
            return (writeOut, settleOut, "text_truncated_or_mismatch", false)
        }
        // 发键前逐字节零漂移复核
        guard let liveBeforeSubmit = self.readAX(inSettle: true),
              DesktopActor.ComposerReadbackEquivalence.matchesExactRawSnapshot(
                liveRaw: liveBeforeSubmit,
                settledRawSnapshot: snapshot
              ) else {
            return (writeOut, settleOut, "text_truncated_or_mismatch", false)
        }
        // 核验全部通过后才执行唯一提交
        self.submitCount += 1
        self.submittedPayloads.append(self.visualBuffer)
        self.visualBuffer = ""
        return (writeOut, settleOut, "submit_unconfirmed_skylight_cleared", true)
    }

    private func applyStepTriggers() {
        let curStep = stepsHistory.count
        if let edit = userEditInjectAtStep, curStep == edit.step {
            visualBuffer += edit.suffix
            stepsHistory[stepsHistory.count - 1] += edit.suffix
        }
        if let midCtx = userMidContextIssueAtStep, curStep == midCtx.step {
            contextIssueValue = midCtx.issue
        }
        if let uStep = unreadableAtStep, curStep == uStep {
            unreadable = true
        }
    }
}

// 1. 精确复现 send-6e5ade88b906 修复前现场：1007 字 + \n\n->\n 折叠 + 1 块滞后，在旧严格模式第 10 步（恰 128 字）误报 chunk_overwrite_detected
do {
    let beforeSim = RichTextEditorSim()
    beforeSim.collapseEmptyParagraph = true
    beforeSim.lagSteps = 1
    let beforeRes = beforeSim.runDelivery(text: fixture1007, richText: false)
    expect("repro_before_fix_1007_stops_at_128_chunk_overwrite",
           !beforeRes.submitted
           && beforeRes.finalDetail == "chunk_overwrite_detected"
           && beforeRes.write.prefixWrittenUTF16 == 128
           && beforeRes.write.totalStepsPosted == 10
           && beforeSim.visualBuffer.count == 128
           && beforeSim.submitCount == 0 && beforeSim.deleteCount == 0,
           "detail=\(beforeRes.finalDetail) prefix=\(beforeRes.write.prefixWrittenUTF16) steps=\(beforeRes.write.totalStepsPosted) buf=\(beforeSim.visualBuffer.count)")

    // 修复后同场景：richText=true 精准识别富文本等价，1007 字 76 步完整写完并核验提交
    let afterSim = RichTextEditorSim()
    afterSim.collapseEmptyParagraph = true
    afterSim.lagSteps = 1
    let afterRes = afterSim.runDelivery(text: fixture1007, richText: true)
    expect("after_fix_1007_chatgpt_collapse_and_lag_delivers_completely",
           afterRes.submitted
           && afterRes.finalDetail == "submit_unconfirmed_skylight_cleared"
           && afterRes.write.totalStepsPosted == 76
           && afterRes.write.usedRichTextEquivalence
           && afterSim.submitCount == 1
           && afterSim.submittedPayloads == [fixture1007]
           && afterSim.visualBuffer.isEmpty && afterSim.deleteCount == 0,
           "detail=\(afterRes.finalDetail) steps=\(afterRes.write.totalStepsPosted) sub=\(afterSim.submitCount)")
}

// 2. 修复后 1007 字最恶劣组合：空段折叠 + 尾 <br> 换行 + NBSP (含 L03..L07 三空格缩进与第1/44步尾空格) + 零宽锚点 + 4 块滞后 + 5 次收敛延迟 + 1 次瞬态重排
do {
    let worstSim = RichTextEditorSim()
    worstSim.collapseEmptyParagraph = true
    worstSim.appendTrailingBreak = true
    worstSim.convertLeadingAndTrailingSpacesToNBSP = true
    worstSim.injectZeroWidthAnchors = true
    worstSim.lagSteps = 4
    worstSim.settleExtraReadsBeforeFlush = 5
    worstSim.transientGlitchStep = 14
    let res = worstSim.runDelivery(text: fixture1007, richText: true)
    expect("after_fix_1007_worst_case_prosemirror_combined_model",
           res.submitted
           && res.finalDetail == "submit_unconfirmed_skylight_cleared"
           && worstSim.submitCount == 1
           && worstSim.submittedPayloads == [fixture1007]
           && res.write.retryReadsCount >= 1
           && res.write.backpressureWaitsCount >= 1
           && (res.settle?.attemptsUsed ?? 0) >= 6,
           "detail=\(res.finalDetail) retries=\(res.write.retryReadsCount) bp=\(res.write.backpressureWaitsCount) settle=\(res.settle?.attemptsUsed ?? -1)")
}

// 3. 127 / 128 / 129 字符边界全矩阵（单行 + 94字空行多行）
for len in [127, 128, 129] {
    let single = String(repeating: "测", count: len - 1) + "!"
    let sSim = RichTextEditorSim()
    sSim.appendTrailingBreak = true
    sSim.convertLeadingAndTrailingSpacesToNBSP = true
    sSim.lagSteps = 1
    let sRes = sSim.runDelivery(text: single, richText: true)
    expect("boundary_single_\(len)_chars",
           sRes.submitted && sSim.submittedPayloads == [single] && sSim.submitCount == 1,
           "len=\(len) detail=\(sRes.finalDetail)")

    let multi = String(fixture1007.prefix(len))
    let mSim = RichTextEditorSim()
    mSim.collapseEmptyParagraph = true
    mSim.appendTrailingBreak = true
    mSim.convertLeadingAndTrailingSpacesToNBSP = true
    mSim.lagSteps = 1
    let mRes = mSim.runDelivery(text: multi, richText: true)
    expect("boundary_multiline_blank_para_\(len)_chars",
           mRes.submitted && mSim.submittedPayloads == [multi] && mSim.submitCount == 1,
           "len=\(len) detail=\(mRes.finalDetail)")
}

// 4. 中文多行空段（\n\n / \n\n\n）、路径、符号、UTF-16 代理对与 ZWJ 复合表情跨 16 单元边界
do {
    let richPayload = [
        "中文第一段：/tmp/demo-workspace/sub_dir-01/file_name.swift (v2.0) #100%",
        "",
        "   - 代理对边界 " + String(repeating: "x", count: 15) + "🚀" + String(repeating: "y", count: 14) + "👨‍👩‍👧‍👦🇨🇳🧪",
        "",
        "",
        "符号全集：!@#$%^&*()_+-=[]{}|;':\",.<>?/`~ 【】（）《》——……"
    ].joined(separator: "\n")
    let steps = SkyLightDriver.buildTypingSteps(richPayload, maxUTF16Units: 16)
    let noNewlineInChunk = steps.allSatisfy { $0 == "\n" || (!$0.contains("\n") && !$0.contains("\r") && $0.utf16.count <= 16) }
    let eSim = RichTextEditorSim()
    eSim.collapseEmptyParagraph = true
    eSim.appendTrailingBreak = true
    eSim.convertLeadingAndTrailingSpacesToNBSP = true
    eSim.injectZeroWidthAnchors = true
    eSim.lagSteps = 2
    let eRes = eSim.runDelivery(text: richPayload, richText: true)
    // 确认 ZWJ 破坏会被严格拦截（绝不误剥 U+200D）
    let corruptedEmoji = String(richPayload.unicodeScalars.filter { $0.value != 0x200D })
    precondition(corruptedEmoji != richPayload, "ZWJ scalar must exist in fixture")
    let zwjGuard = DesktopActor.ComposerReadbackEquivalence.matchFull(expected: richPayload, observed: corruptedEmoji, richText: true)
    expect("multiline_cjk_paths_symbols_emoji_zwj_verified",
           noNewlineInChunk && eRes.submitted && eSim.submittedPayloads == [richPayload] && !zwjGuard.matched,
           "noNl=\(noNewlineInChunk) detail=\(eRes.finalDetail) zwjGuard=\(zwjGuard.matched)")
}

// 5. 段落感知 AX 子树正文重组验证（保留空段落 \n\n，不把同段内多个 AXStaticText 裂成多行，保留纯空格草稿）
do {
    typealias N = DesktopActor.ComposerReadbackEquivalence.RichTextAXNode
    let tree = N(role: "AXTextArea", children: [
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "第一段正文。")]),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "\n")]),
        N(role: "AXGroup", children: [
            N(role: "AXStaticText", value: "1. 路径："),
            N(role: "AXStaticText", value: "/tmp/demo/repo"),
        ]),
        N(role: "AXGroup", children: []),
    ])
    let reconstructed = DesktopActor.ComposerReadbackEquivalence.reconstructParagraphTreeText(tree)
    let emptyTree = N(role: "AXTextArea", children: [N(role: "AXGroup", children: [N(role: "AXStaticText", value: "\n")])])
    let spaceDraftTree = N(role: "AXTextArea", children: [N(role: "AXGroup", children: [N(role: "AXStaticText", value: "   ")])])
    expect("paragraph_tree_reconstruction_preserves_blank_line_and_inline_runs",
           reconstructed == "第一段正文。\n\n1. 路径：/tmp/demo/repo"
           && DesktopActor.ComposerReadbackEquivalence.reconstructParagraphTreeText(emptyTree) == ""
           && DesktopActor.ComposerReadbackEquivalence.reconstructParagraphTreeText(spaceDraftTree) == "   ",
           "got=\(reconstructed.debugDescription)")

    // 5b. Chromium AX 顶层 AXValue 省略中间空段但 AXChildren 保留 AXEmptyGroup 合并核验（含反例防放宽）
    let chatGptLiveTree = N(role: "AXTextArea", children: [
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "第一段正文。")]),
        N(role: "AXGroup", children: []),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "1. 第二段首块")]),
    ])
    let mergedLive = DesktopActor.ComposerReadbackEquivalence.mergeTopValueWithStructuredParagraphTree(
        topRaw: "第一段正文。\n1. 第二段首块",
        root: chatGptLiveTree
    )
    let deletedBlankTree = N(role: "AXTextArea", children: [
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "第一段正文。")]),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "1. 第二段首块")]),
    ])
    let mergedDeleted = DesktopActor.ComposerReadbackEquivalence.mergeTopValueWithStructuredParagraphTree(
        topRaw: "第一段正文。\n1. 第二段首块",
        root: deletedBlankTree
    )
    let leadingDecoTree = N(role: "AXTextArea", children: [
        N(role: "AXGroup", children: []),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "第一段正文。")]),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "1. 第二段首块")]),
    ])
    let mergedLeadingDeco = DesktopActor.ComposerReadbackEquivalence.mergeTopValueWithStructuredParagraphTree(
        topRaw: "第一段正文。\n1. 第二段首块",
        root: leadingDecoTree
    )
    let mismatchedChildTree = N(role: "AXTextArea", children: [
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "第一段正文。")]),
        N(role: "AXGroup", children: []),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "其他无关文案")]),
    ])
    let mergedMismatch = DesktopActor.ComposerReadbackEquivalence.mergeTopValueWithStructuredParagraphTree(
        topRaw: "第一段正文。\n1. 第二段首块",
        root: mismatchedChildTree
    )
    let crossSlotTree = N(role: "AXTextArea", children: [
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "A")]),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "B")]),
        N(role: "AXGroup", children: []),
        N(role: "AXGroup", children: []),
        N(role: "AXGroup", children: [N(role: "AXStaticText", value: "C")]),
    ])
    let mergedCrossSlot = DesktopActor.ComposerReadbackEquivalence.mergeTopValueWithStructuredParagraphTree(
        topRaw: "A\n\nB\nC",
        root: crossSlotTree
    )
    expect("chromium_top_value_merged_with_axemptygroup_tree_strict_guards",
           mergedLive == "第一段正文。\n\n1. 第二段首块"
           && mergedDeleted == "第一段正文。\n1. 第二段首块"
           && mergedLeadingDeco == nil
           && mergedMismatch == nil
           && mergedCrossSlot == nil,
           "live=\(String(describing: mergedLive)) del=\(String(describing: mergedDeleted)) lead=\(String(describing: mergedLeadingDeco)) mis=\(String(describing: mergedMismatch)) cross=\(String(describing: mergedCrossSlot))")
}

// 6. 反例矩阵：真实覆盖、用户改稿（中文/空格/Tab/内部回车/合并行/多尾换行）、NFC 篡改、切入/附件/切会话/失焦、真截断、状态丢失、不可读
do {
    // 6a. 真实块覆盖（类似 75c6f838）：第 2 块即停，0 提交、0 盲删
    let ovSim = RichTextEditorSim()
    ovSim.overwriteMode = true
    let ovRes = ovSim.runDelivery(text: fixture1007, richText: true)
    expect("neg_real_chunk_overwrite_stops_at_chunk2",
           !ovRes.submitted && ovRes.finalDetail == "chunk_overwrite_detected"
           && ovSim.postedChunks == 2 && ovSim.submitCount == 0 && ovSim.deleteCount == 0,
           "detail=\(ovRes.finalDetail) chunks=\(ovSim.postedChunks)")

    // 6b. 用户写中混入草稿（中文、单空格、Tab、中间回车）-> 全部拒绝、保留用户草稿、0 提交、0 盲删
    for (tag, suffix) in [("zh_draft", "用户草稿"), ("extra_space", " "), ("extra_tab", "\t"), ("mid_newline", "\n用户新行")] {
        let uSim = RichTextEditorSim()
        uSim.collapseEmptyParagraph = true
        uSim.userEditInjectAtStep = (step: 3, suffix: suffix)
        let uRes = uSim.runDelivery(text: fixture1007, richText: true)
        expect("neg_midwrite_user_edit_\(tag)",
               !uRes.submitted && uRes.finalDetail == "chunk_overwrite_detected"
               && uSim.visualBuffer.contains(suffix)
               && uSim.submitCount == 0 && uSim.deleteCount == 0,
               "tag=\(tag) detail=\(uRes.finalDetail)")
    }

    // 6c. 写中上下文中断：目标窗用户输入 / 附件插入 / 会话切换 / 焦点变化 -> 立即中止，0 提交、0 盲删
    for (tag, issue) in [
        ("user_input", "write_unverified_user_input_detected"),
        ("attachment", "write_unverified_attachments_changed"),
        ("session", "write_unverified_session_changed"),
        ("focus", "write_unverified_focus_changed"),
    ] {
        let cSim = RichTextEditorSim()
        cSim.collapseEmptyParagraph = true
        cSim.userMidContextIssueAtStep = (step: 5, issue: issue)
        let cRes = cSim.runDelivery(text: fixture1007, richText: true)
        expect("neg_midwrite_context_\(tag)",
               !cRes.submitted && cRes.finalDetail == issue
               && cSim.submitCount == 0 && cSim.deleteCount == 0,
               "tag=\(tag) detail=\(cRes.finalDetail)")
    }

    // 6d. 真实截断（1007 字冻死在 500 字）-> text_truncated_or_mismatch，0 提交
    let trSim = RichTextEditorSim()
    trSim.collapseEmptyParagraph = true
    trSim.truncateAtChars = 500
    let trRes = trSim.runDelivery(text: fixture1007, richText: true)
    expect("neg_real_truncation_1007_to_500_blocked",
           !trRes.submitted && trRes.finalDetail == "text_truncated_or_mismatch"
           && trSim.submitCount == 0 && trSim.deleteCount == 0,
           "detail=\(trRes.finalDetail)")

    // 6e. 写后正文消失（state_lost）与不可读（unreadable）
    let lsSim = RichTextEditorSim()
    lsSim.loseStateAtStep = 4
    let lsRes = lsSim.runDelivery(text: fixture1007, richText: true)
    let urSim = RichTextEditorSim()
    urSim.unreadableAtStep = 4
    let urRes = urSim.runDelivery(text: fixture1007, richText: true)
    expect("neg_state_lost_and_unreadable_blocked",
           !lsRes.submitted && lsRes.finalDetail == "write_unverified_state_lost"
           && !urRes.submitted && urRes.finalDetail == "write_unverified_unreadable"
           && lsSim.submitCount == 0 && urSim.submitCount == 0,
           "ls=\(lsRes.finalDetail) ur=\(urRes.finalDetail)")

    // 6f. 行合并（\n\n 完全丢失成 0 换行）、NFC/NFD 篡改、末尾多出双换行、末尾多空格 -> 严格拒绝
    let eqMerged = DesktopActor.ComposerReadbackEquivalence.matchFull(expected: "第一段\n\n第二段", observed: "第一段第二段", richText: true)
    let eqNFC = DesktopActor.ComposerReadbackEquivalence.matchFull(expected: "e\u{0301}", observed: "\u{00E9}", richText: true)
    let eqDoubleTail = DesktopActor.ComposerReadbackEquivalence.matchFull(expected: "第一段", observed: "第一段\n\n", richText: true)
    let eqTailSpace = DesktopActor.ComposerReadbackEquivalence.matchFull(expected: "第一段", observed: "第一段 ", richText: true)
    let eqMidNl = DesktopActor.ComposerReadbackEquivalence.matchFull(expected: "第一段正文", observed: "第一段\n正文", richText: true)
    expect("neg_equivalence_strict_guards",
           !eqMerged.matched && !eqNFC.matched && !eqDoubleTail.matched && !eqTailSpace.matched && !eqMidNl.matched,
           "merged=\(eqMerged.matched) nfc=\(eqNFC.matched) dbl=\(eqDoubleTail.matched) sp=\(eqTailSpace.matched) midNl=\(eqMidNl.matched)")

    // 6g. 写前保护（有草稿 / 有附件 / 错会话）：0 写入、0 残文、beforeFirstWrite == true
    for preIssue in ["preflight_draft_not_empty", "preflight_draft_has_attachments", "preflight_session_not_matched"] {
        let pSim = RichTextEditorSim()
        pSim.preflightIssueValue = preIssue
        let pRes = pSim.runDelivery(text: fixture1007, richText: true)
        expect("neg_preflight_zero_write_\(preIssue)",
               !pRes.submitted && pRes.finalDetail == preIssue
               && pRes.write.beforeFirstWrite && pSim.postedChunks == 0 && pSim.postedNewlines == 0 && pSim.visualBuffer.isEmpty,
               "detail=\(pRes.finalDetail) chunks=\(pSim.postedChunks)")
    }
    // 6h. R16 审查第 1 条全部 5 类反例 + 三层分离回归（DesktopActor.ComposerReadbackEquivalence / executeChunkedWriteAndVerify / settleRichTextReadback）
    do {
        typealias Eq = DesktopActor.ComposerReadbackEquivalence

        // R16-1: 零折叠证据时 matchFull("A\n\nB", "A\nB") 必须拒绝；先展开后缩减必须拒绝
        let noEvCollapse = Eq.matchFull(expected: "A\n\nB", observed: "A\nB", richText: true)
        var shrinkEv = Eq.WriteReadbackEvidence(chunkedRichTextWrite: true, isRichTextComposer: true)
        let pExpand = Eq.matchPrefix(expectedPrefix: "A\n\n", observed: "A\n\n", richText: true, stepIndex: 3, evidence: &shrinkEv)
        let pShrink = Eq.matchPrefix(expectedPrefix: "A\n\nB", observed: "A\nB", richText: true, stepIndex: 4, evidence: &shrinkEv)
        expect("r16_engine_neg1_unverified_or_shrunk_blank_line_blocked",
               !noEvCollapse.matched && noEvCollapse.mismatchReason == "unverified_newline_collapse"
               && pExpand.matched && !pShrink.matched && pShrink.mismatchReason == "newline_slot_shrunk_after_expansion",
               "noEv=\(noEvCollapse) pExp=\(pExpand) pShr=\(pShrink)")

        // R16-2: 预期 A\nB 实际多添空行 A\n\nB -> 层 1/层 2/层 3 全部拒绝
        let extraPrefix = Eq.matchPrefix(expectedPrefix: "A\nB", observed: "A\n\nB", richText: true)
        let extraFull = Eq.matchFull(expected: "A\nB", observed: "A\n\nB", richText: true)
        let extraClean = Eq.matchFull(expected: "A\nB", observed: "A\n\nB", richText: true, tier: .strictCleanup)
        expect("r16_engine_neg2_extra_blank_line_blocked_all_tiers",
               !extraPrefix.matched && !extraFull.matched && !extraClean.matched
               && extraFull.mismatchReason == "newline_run_exceeded_expected",
               "pref=\(extraPrefix) full=\(extraFull) clean=\(extraClean)")

        // R16-3: 正文中间新增 U+200B / U+FEFF / U+2060 以及内部换行旁零宽字符 -> 全部拒绝；仅文档极首/极尾光标锚点放行
        let zwInline200b = Eq.matchFull(expected: "AB", observed: "A\u{200B}B", richText: true)
        let zwInlineFeff = Eq.matchFull(expected: "AB", observed: "A\u{FEFF}B", richText: true)
        let zwInline2060 = Eq.matchFull(expected: "AB", observed: "A\u{2060}B", richText: true)
        let zwMidNl = Eq.matchFull(expected: "A\nB", observed: "A\u{FEFF}\nB", richText: true)
        let zwEdgeOk = Eq.matchFull(expected: "A\nB", observed: "\u{200B}A\nB\u{2060}\n", richText: true)
        expect("r16_engine_neg3_inline_zwsp_blocked_only_doc_edges_allowed",
               !zwInline200b.matched && !zwInlineFeff.matched && !zwInline2060.matched && !zwMidNl.matched && zwEdgeOk.matched,
               "200b=\(zwInline200b.matched) feff=\(zwInlineFeff.matched) 2060=\(zwInline2060.matched) midNl=\(zwMidNl.matched) edge=\(zwEdgeOk.matched)")

        // R16-4: 预期尾 1-2 个换行消失（A\n -> A、A\n\n -> A、A\n\n -> A\n）-> 全部拒绝；预期无尾换行多 1 合成 <br> 放行
        let dropTail1 = Eq.matchFull(expected: "A\n", observed: "A", richText: true)
        let dropTail2 = Eq.matchFull(expected: "A\n\n", observed: "A", richText: true)
        let dropTail2to1 = Eq.matchFull(expected: "A\n\n", observed: "A\n", richText: true)
        let synthTail1Ok = Eq.matchFull(expected: "A", observed: "A\n", richText: true)
        let synthTail2Blocked = Eq.matchFull(expected: "A", observed: "A\n\n", richText: true)
        expect("r16_engine_neg4_expected_trailing_newlines_never_dropped",
               !dropTail1.matched && !dropTail2.matched && !dropTail2to1.matched
               && synthTail1Ok.matched && !synthTail2Blocked.matched,
               "d1=\(dropTail1.matched) d2=\(dropTail2.matched) d21=\(dropTail2to1.matched) s1=\(synthTail1Ok.matched) s2=\(synthTail2Blocked.matched)")

        // R16-5: 层 3 (strictCleanup / noSubmit) 即使有写中折叠证据也严禁放行 A\n\nB -> A\nB；零漂移锁拦截 1 字节变化
        var collapsedEv = Eq.WriteReadbackEvidence(chunkedRichTextWrite: true, isRichTextComposer: true)
        collapsedEv.maxObservedNewlinesBySlot[1] = 1
        collapsedEv.confirmedCollapsedSlots[1] = 1
        let tier2Allowed = Eq.matchFull(expected: "A\n\nB", observed: "A\nB", richText: true, tier: .submitAuthorization, evidence: collapsedEv)
        let tier3Blocked = Eq.matchFull(expected: "A\n\nB", observed: "A\nB", richText: true, tier: .strictCleanup, evidence: collapsedEv)
        let driftBlocked = !Eq.matchesExactRawSnapshot(liveRaw: "\u{200B}A\nB \n", settledRawSnapshot: "\u{200B}A\nB\n")
        let settleNoFabricate = DesktopActor.settleRichTextReadback(
            expected: "A\n\nB",
            richText: true,
            maxAttempts: 3,
            intervalUs: 10_000,
            authorizationTier: .submitAuthorization,
            writeEvidence: .none,
            readText: { "A\nB" },
            sleepUs: { _ in }
        )
        expect("r16_engine_neg5_tier3_forbids_collapse_and_settle_never_fabricates_evidence",
               tier2Allowed.matched && !tier3Blocked.matched
               && tier3Blocked.mismatchReason == "strict_cleanup_forbids_newline_collapse"
               && driftBlocked && !settleNoFabricate.matched,
               "t2=\(tier2Allowed) t3=\(tier3Blocked) drift=\(driftBlocked) settle=\(settleNoFabricate)")
    }
}

print(failed == 0 ? "r15fix engine tests: all passed (\(total)/\(total))" : "r15fix engine tests: \(failed) failed")
exit(failed == 0 ? 0 : 1)
'''


APPKIT_NSTEXTVIEW_HARNESS = r'''
import AppKit
import CoreGraphics
import Foundation

// 独立无焦点 AppKit NSTextView + ProseMirror 等价 AX 读回包装器：
// - 以 .accessory 策略运行，绝不激活应用、绝不抢前台焦点、绝不触碰剪贴板；
// - 用生产 SkyLightDriver.buildTypingSteps 生成真实 CGEvent（Unicode 分块 + Shift+Return），
//   经 macOS CoreGraphics/AppKit 原生 NSEvent(cgEvent:) 喂给真实 NSTextView；
// - 同时验证 DesktopActor.executeChunkedWriteAndVerify + settleRichTextReadback 端到端完整投递 1007 字。

final class IsolatedRichTextView: NSTextView {
    var submittedPayloads: [String] = []

    override func keyDown(with event: NSEvent) {
        if event.keyCode == 36 {
            if event.modifierFlags.contains(.shift) {
                insertText("\n", replacementRange: selectedRange())
            } else {
                submittedPayloads.append(self.string)
                self.string = ""
            }
            return
        }
        if let chars = event.characters, !chars.isEmpty {
            insertText(chars, replacementRange: selectedRange())
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)

let frontBefore = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? 0
let pb = NSPasteboard.general
let pbCountBefore = pb.changeCount

let window = NSWindow(
    contentRect: NSRect(x: -4000, y: -4000, width: 640, height: 320),
    styleMask: [.titled],
    backing: .buffered,
    defer: false
)
window.title = "SynapseIsolatedRichTextFixture"
let textView = IsolatedRichTextView(frame: NSRect(x: 0, y: 0, width: 640, height: 320))
textView.isRichText = true
textView.isEditable = true
window.contentView = textView
window.orderBack(nil)

let fixture1007 = ProcessInfo.processInfo.environment["R15FIX_TEXT_1007"] ?? ""
precondition(fixture1007.count == 1007)

func readProseMirrorNormalizedAX() -> String {
    // 模拟 ChatGPT ProseMirror AXValue 读回：空段 \n\n -> \n，行首空格 -> NBSP，尾 <br> 换行 + 零宽锚点
    var s = textView.string
    while s.contains("\n\n") {
        s = s.replacingOccurrences(of: "\n\n", with: "\n")
    }
    let lines = s.components(separatedBy: "\n").map { line -> String in
        var chars = Array(line)
        var i = 0
        while i < chars.count && chars[i] == " " {
            chars[i] = "\u{00A0}"
            i += 1
        }
        return String(chars)
    }
    s = lines.joined(separator: "\n")
    if !s.isEmpty {
        s = "\u{200B}" + s + "\n"
    }
    return s
}

func feedCGEventToTextView(_ cgEvent: CGEvent) -> Bool {
    guard let nsEvent = NSEvent(cgEvent: cgEvent) else { return false }
    textView.keyDown(with: nsEvent)
    return true
}

let src = CGEventSource(stateID: .hidSystemState)!

var failed = 0
var total = 0
func expect(_ name: String, _ cond: Bool, _ msg: String = "") {
    total += 1
    if cond {
        print("[PASS] \(name)")
    } else {
        print("[FAIL] \(name): \(msg)")
        failed += 1
    }
}

func runRealCGEventDelivery(_ payload: String) -> (ok: Bool, detail: String, submitted: [String], residual: String) {
    textView.string = ""
    textView.submittedPayloads = []
    let hooks = DesktopActor.ChunkedWriteHooks(
        preflight: { textView.string.isEmpty ? nil : "preflight_draft_not_empty" },
        contextIssueAfterWrite: { nil },
        isComposerFocused: { true },
        readText: { _ in readProseMirrorNormalizedAX() },
        sendNewline: { auth in
            guard auth(),
                  let down = CGEvent(keyboardEventSource: src, virtualKey: 36, keyDown: true) else { return false }
            down.flags = .maskShift
            return feedCGEventToTextView(down)
        },
        sendChunk: { chunk, auth in
            guard auth(),
                  let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true) else { return false }
            down.flags = []
            var utf16 = Array(chunk.utf16)
            down.keyboardSetUnicodeString(stringLength: utf16.count, unicodeString: &utf16)
            return feedCGEventToTextView(down)
        },
        sleepUs: { _ in }
    )
    let writeOut = DesktopActor.executeChunkedWriteAndVerify(expectedText: payload, richText: true, maxUTF16Units: 16, hooks: hooks)
    guard writeOut.ok else {
        return (false, writeOut.detail ?? "write_failed", textView.submittedPayloads, textView.string)
    }
    let settleOut = DesktopActor.settleRichTextReadback(
        expected: payload,
        richText: true,
        maxAttempts: 5,
        intervalUs: 10_000,
        authorizationTier: .submitAuthorization,
        writeEvidence: writeOut.evidence,
        readText: { readProseMirrorNormalizedAX() },
        sleepUs: { _ in }
    )
    guard settleOut.matched, !settleOut.sawUnreadable, let snapshot = settleOut.settledRawSnapshot else {
        return (false, "text_truncated_or_mismatch", textView.submittedPayloads, textView.string)
    }
    guard DesktopActor.ComposerReadbackEquivalence.matchesExactRawSnapshot(
        liveRaw: readProseMirrorNormalizedAX(),
        settledRawSnapshot: snapshot
    ) else {
        return (false, "text_truncated_or_mismatch", textView.submittedPayloads, textView.string)
    }
    guard let retDown = CGEvent(keyboardEventSource: src, virtualKey: 36, keyDown: true) else {
        return (false, "write_unverified_submit_key", textView.submittedPayloads, textView.string)
    }
    retDown.flags = []
    _ = feedCGEventToTextView(retDown)
    return (true, "submit_unconfirmed_skylight_cleared", textView.submittedPayloads, textView.string)
}

// 1. 1007 字脱敏同构正文通过真实 CGEvent -> NSEvent -> NSTextView 完整投递并唯一提交
let r1007 = runRealCGEventDelivery(fixture1007)
expect("isolated_appkit_nstextview_1007_full_delivery",
       r1007.ok && r1007.submitted.count == 1 && r1007.submitted[0] == fixture1007 && r1007.residual.isEmpty,
       "ok=\(r1007.ok) detail=\(r1007.detail) subCount=\(r1007.submitted.count) subLen=\(r1007.submitted.first?.count ?? -1) res=\(r1007.residual.count)")

// 2. 127 / 128 / 129 + 中文空段 + 路径 + 表情代理对通过真实 CGEvent -> NSTextView
let emojiMulti = String(fixture1007.prefix(129)) + "\n\n边界表情🚀👨‍👩‍👧‍👦🇨🇳 /tmp/a_b-c/d.txt"
let rEmoji = runRealCGEventDelivery(emojiMulti)
expect("isolated_appkit_nstextview_129_emoji_multiline",
       rEmoji.ok && rEmoji.submitted.count == 1 && rEmoji.submitted[0] == emojiMulti && rEmoji.residual.isEmpty,
       "ok=\(rEmoji.ok) detail=\(rEmoji.detail) subLen=\(rEmoji.submitted.first?.count ?? -1)")

// 3. 零抢焦点、零触碰剪贴板
let frontAfter = NSWorkspace.shared.frontmostApplication?.processIdentifier ?? 0
let pbCountAfter = pb.changeCount
expect("isolated_appkit_zero_focus_steal_and_zero_clipboard",
       frontBefore == frontAfter && pbCountBefore == pbCountAfter && !NSApp.isActive,
       "frontBefore=\(frontBefore) frontAfter=\(frontAfter) pbBefore=\(pbCountBefore) pbAfter=\(pbCountAfter) active=\(NSApp.isActive)")

window.close()
print(failed == 0 ? "isolated appkit nstextview tests: all passed (\(total)/\(total))" : "isolated appkit nstextview tests: \(failed) failed")
exit(failed == 0 ? 0 : 1)
'''


UI_CLASSIFICATION_TEST_MAIN = r'''
import Foundation

var failed = 0
var total = 0
func expect(_ name: String, _ cond: Bool, _ msg: String = "") {
    total += 1
    if cond {
        print("[PASS] \(name)")
    } else {
        print("[FAIL] \(name): \(msg)")
        failed += 1
    }
}

let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent("synapse-r15fix-ui-\(UUID().uuidString)")
try! FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: tmpDir) }

func writeTask(_ id: String, _ obj: [String: Any]) {
    let dir = tmpDir.appendingPathComponent("dispatches/\(id)")
    try! FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let data = try! JSONSerialization.data(withJSONObject: obj)
    try! data.write(to: dir.appendingPathComponent("task.json"))
}

// 1. 复现 send-6e5ade88b906 现场记录（status=deferred_no_flash, deliveryState=submitted_unconfirmed, receiptDetail=chunk_overwrite_detected, submitObserved=false）
writeTask("send-6e5ade88b906", [
    "task": "send-6e5ade88b906",
    "mode": "send",
    "callerAgent": "agy",
    "callerSession": "caller-1",
    "targetAgent": "codex",
    "targetSession": "target-1",
    "status": "deferred_no_flash",
    "deliveryState": "submitted_unconfirmed",
    "receiptVerified": false,
    "receiptDetail": "chunk_overwrite_detected",
    "detail": "chunk_overwrite_detected",
    "submitObserved": false,
    "autoResendAllowed": false,
    "recoveryState": "unconfirmed_readonly",
    "updatedAt": 1798761215,
])

// 2. 其他未提交残文类型（write_unverified_* / text_truncated_or_mismatch / cleanup_aborted_content_changed）
let residueCases = [
    ("send-res-01", "write_unverified_user_input_detected"),
    ("send-res-02", "write_unverified_session_changed"),
    ("send-res-03", "write_unverified_attachments_changed"),
    ("send-res-04", "write_unverified_focus_changed"),
    ("send-res-05", "write_unverified_state_lost"),
    ("send-res-06", "text_truncated_or_mismatch"),
    ("send-res-07", "cleanup_aborted_content_changed"),
]
for (idx, (tid, det)) in residueCases.enumerated() {
    writeTask(tid, [
        "task": tid,
        "mode": "send",
        "callerAgent": "agy",
        "callerSession": "caller-1",
        "targetAgent": "codex",
        "targetSession": "target-1",
        "status": "deferred_no_flash",
        "deliveryState": "submitted_unconfirmed",
        "receiptVerified": false,
        "receiptDetail": det,
        "submitObserved": false,
        "autoResendAllowed": false,
        "updatedAt": 1798761210 - idx,
    ])
}

// 3. 已提交但尚未核验实收（submitObserved=true, submit_unconfirmed_skylight_cleared）
writeTask("send-sub-unconf", [
    "task": "send-sub-unconf",
    "mode": "send",
    "callerAgent": "agy",
    "callerSession": "caller-1",
    "targetAgent": "codex",
    "targetSession": "target-1",
    "status": "deferred_no_flash",
    "deliveryState": "submitted_unconfirmed",
    "receiptVerified": false,
    "receiptDetail": "submit_unconfirmed_skylight_cleared",
    "submitObserved": true,
    "autoResendAllowed": false,
    "recoveryState": "unconfirmed_readonly",
    "updatedAt": 1798761200,
])

// 4. 写前安全退避但不可自动重试（冷启夺焦风险）
writeTask("send-pre-manual", [
    "task": "send-pre-manual",
    "mode": "send",
    "callerAgent": "agy",
    "callerSession": "caller-1",
    "targetAgent": "agy",
    "targetSession": "target-2",
    "status": "deferred_no_flash",
    "deliveryState": "deferred",
    "receiptVerified": false,
    "receiptDetail": "preflight_cold_start_focus_risk_no_flash",
    "submitObserved": false,
    "autoResendAllowed": false,
    "updatedAt": 1798761195,
])

// 5. 纯写前可重试退避（0 写入、0 残文、autoResendAllowed=true）
writeTask("send-pre-retry", [
    "task": "send-pre-retry",
    "mode": "send",
    "callerAgent": "agy",
    "callerSession": "caller-1",
    "targetAgent": "codex",
    "targetSession": "target-1",
    "status": "deferred_no_flash",
    "deliveryState": "deferred",
    "receiptVerified": false,
    "receiptDetail": "preflight_window_hidden_no_flash",
    "submitObserved": false,
    "autoResendAllowed": true,
    "updatedAt": 1798761190,
])

// 6. 已唯一实收核验对照
writeTask("send-verified-ok", [
    "task": "send-verified-ok",
    "mode": "send",
    "callerAgent": "agy",
    "callerSession": "caller-1",
    "targetAgent": "codex",
    "targetSession": "target-1",
    "status": "woken",
    "deliveryState": "delivered_verified",
    "receiptVerified": true,
    "receiptDetail": "verified_unique_receipt",
    "submitObserved": true,
    "autoResendAllowed": false,
    "updatedAt": 1798761185,
])

let prevSyn = getenv("SYNAPSE_HOME").map { String(cString: $0) }
setenv("SYNAPSE_HOME", tmpDir.path, 1)
defer {
    if let s = prevSyn { setenv("SYNAPSE_HOME", s, 1) } else { unsetenv("SYNAPSE_HOME") }
}

let tasks = DispatchTaskSummary.loadRecentFast(limit: 50)
func findTask(_ id: String) -> DispatchTaskSummary? { tasks.first(where: { $0.task == id }) }

// 校验 1: send-6e5ade88b906 严禁出现「待重试 / Retry」，必须明确标注未提交有残文仅核查
L10n.overrideLang = .zh
let tField = findTask("send-6e5ade88b906")!
let zhFieldLabel = tField.statusLabel
let zhFieldRecLine = tField.displayRecoveryLine ?? ""
let detailField = DispatchTaskSummary.loadTaskDetailReadOnly(taskId: "send-6e5ade88b906")
let zhFieldDelivery = L10n.deliveryStateLabel(
    detailField.deliveryState,
    receiptVerified: detailField.receiptVerified,
    receiptDetail: detailField.receiptDetail,
    submitObserved: detailField.submitObserved,
    lang: .zh
)
L10n.overrideLang = .en
let enFieldLabel = tField.statusLabel
let enFieldDelivery = L10n.deliveryStateLabel(
    detailField.deliveryState,
    receiptVerified: detailField.receiptVerified,
    receiptDetail: detailField.receiptDetail,
    submitObserved: detailField.submitObserved,
    lang: .en
)
expect("ui_field_6e5ade88b906_never_labeled_retry",
       !zhFieldLabel.contains("待重试")
       && !enFieldLabel.contains("Retry")
       && zhFieldLabel.contains("未提交") && zhFieldLabel.contains("残文")
       && enFieldLabel.contains("Unsubmitted") && enFieldLabel.contains("Residue")
       && tField.recoveryState == "unsubmitted_residue_readonly"
       && zhFieldRecLine.contains("未提交有残文")
       && zhFieldDelivery.contains("未提交") && zhFieldDelivery.contains("残文")
       && enFieldDelivery.contains("Unsubmitted") && enFieldDelivery.contains("Residue")
       && detailField.submitObserved == false && detailField.autoResendAllowed == false,
       "zh=\(zhFieldLabel) en=\(enFieldLabel) rec=\(tField.recoveryState ?? "") line=\(zhFieldRecLine) delZh=\(zhFieldDelivery)")

// 校验 2: 所有未提交残文错误码均不标待重试，全部归类为 unsubmittedResidueReadonly
L10n.overrideLang = .zh
for (tid, det) in residueCases {
    let item = findTask(tid)!
    let lblZh = item.statusLabel
    let lblEn = L10n.taskStatusLabel(
        status: item.status, deliveryState: item.deliveryState, receiptVerified: item.receiptVerified,
        receiptDetail: item.receiptDetail, submitObserved: item.submitObserved,
        autoResendAllowed: item.autoResendAllowed, recoveryState: item.recoveryState, lang: .en
    )
    expect("ui_residue_case_\(det)_not_retry",
           !lblZh.contains("待重试") && !lblEn.contains("Retry")
           && lblZh.contains("未提交") && item.recoveryState == "unsubmitted_residue_readonly"
           && TaskMonitorGrouping.needsAttention(item),
           "det=\(det) zh=\(lblZh) en=\(lblEn) rec=\(item.recoveryState ?? "")")
}

// 校验 3: 已提交未确认 vs 未提交残文 vs 写前不重试退避 vs 写前可重试退避 vs 唯一实收，五态完全区分
let tSub = findTask("send-sub-unconf")!
let tPreMan = findTask("send-pre-manual")!
let tPreRetry = findTask("send-pre-retry")!
let tVer = findTask("send-verified-ok")!
let lblSub = tSub.statusLabel
let lblPreMan = tPreMan.statusLabel
let lblPreRetry = tPreRetry.statusLabel
let lblVer = tVer.statusLabel
expect("ui_five_state_distinction",
       !lblSub.contains("待重试") && !lblSub.contains("残文") && lblSub.contains("提交未知")
       && !lblPreMan.contains("待重试") && lblPreMan.contains("写前退避")
       && lblPreRetry == "已禁切窗·待重试"
       && lblVer == "已实收"
       && L10n.statusLabel("deferred_no_flash", lang: .zh) == "已禁切窗·待重试",
       "sub=\(lblSub) preMan=\(lblPreMan) preRetry=\(lblPreRetry) ver=\(lblVer)")

print(failed == 0 ? "r15fix ui classification tests: all passed (\(total)/\(total))" : "r15fix ui classification tests: \(failed) failed")
exit(failed == 0 ? 0 : 1)
'''


class R15FixRichTextResidueTests(unittest.TestCase):
    def test_production_richtext_engine_matrix_and_128_repro(self) -> None:
        with tempfile.TemporaryDirectory(prefix="synapse-r15fix-engine-") as td:
            tdir = Path(td)
            src = tdir / "main.swift"
            bin_path = tdir / "r15fix_engine_tests"
            src.write_text(_extract_prod_richtext_swift() + "\n" + ENGINE_TEST_MAIN, encoding="utf-8")
            comp = subprocess.run(["swiftc", "-O", str(src), "-o", str(bin_path)], capture_output=True, text=True)
            self.assertEqual(comp.returncode, 0, comp.stderr)
            env = dict(os.environ)
            env["R15FIX_TEXT_1007"] = SANITIZED_1007_TEXT
            run = subprocess.run([str(bin_path)], env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + "\n" + run.stderr)
            self.assertIn("all passed", run.stdout)

    def test_isolated_appkit_nstextview_real_cgevent_pipeline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="synapse-r15fix-appkit-") as td:
            tdir = Path(td)
            engine_file = tdir / "engine.swift"
            main_file = tdir / "main.swift"
            bin_path = tdir / "r15fix_appkit_test"
            engine_file.write_text(_extract_prod_richtext_swift(), encoding="utf-8")
            main_file.write_text(APPKIT_NSTEXTVIEW_HARNESS, encoding="utf-8")
            arch = platform.machine()
            comp = subprocess.run(
                [
                    "swiftc", "-O", "-target", f"{arch}-apple-macos12.0",
                    "-framework", "AppKit", "-framework", "CoreGraphics",
                    str(engine_file), str(main_file), "-o", str(bin_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(comp.returncode, 0, comp.stderr)
            env = dict(os.environ)
            env["R15FIX_TEXT_1007"] = SANITIZED_1007_TEXT
            run = subprocess.run([str(bin_path)], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + "\n" + run.stderr)
            self.assertIn("all passed", run.stdout)

    def test_ui_failure_classification_distinguishes_residue_from_retryable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="synapse-r15fix-ui-") as td:
            tdir = Path(td)
            main_file = tdir / "main.swift"
            bin_path = tdir / "r15fix_ui_test"
            main_file.write_text(UI_CLASSIFICATION_TEST_MAIN, encoding="utf-8")
            arch = platform.machine()
            comp = subprocess.run(
                [
                    "swiftc", "-O", "-target", f"{arch}-apple-macos12.0",
                    "-framework", "AppKit", "-lsqlite3",
                    str(I18N_SRC), str(STORE_SRC), str(main_file),
                    "-o", str(bin_path),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(comp.returncode, 0, comp.stderr)
            run = subprocess.run([str(bin_path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + "\n" + run.stderr)
            self.assertIn("all passed", run.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
