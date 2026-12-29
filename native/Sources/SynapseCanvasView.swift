import AppKit
import CoreGraphics
import Foundation

// MARK: - 响应式交互式神经突触拓扑画布（自适应任意窗口拉伸与全屏 + 与下方配置双向实时联动）

final class SynapseCanvasView: NSView {
    var selectedAgentId: String? = "agy" {
        didSet { needsDisplay = true }
    }
    var permissionsReady: Bool = false {
        didSet { needsDisplay = true }
    }
    var activeTasks: [DispatchTaskSummary] = [] {
        didSet { needsDisplay = true }
    }
    var lang: AppLang = .zh {
        didSet { needsDisplay = true }
    }

    var onSelectAgent: ((String) -> Void)?
    var onCycleAgentMode: ((String) -> Void)?
    var modeProvider: ((String) -> String)?
    var appProvider: ((String) -> String)?
    var terminalProvider: ((String) -> String)?
    var disabledAgentsProvider: (() -> Set<String>)?

    private func visibleAgents() -> [AgentMeta] {
        let disabled = disabledAgentsProvider?() ?? SynapseConfigStore.disabledAgents()
        return SynapseConfigStore.installedAgents.filter { !disabled.contains($0.id) }
    }

    private func resolvedMode(for agentId: String) -> String {
        modeProvider?(agentId) ?? SynapseConfigStore.currentMode(for: agentId)
    }

    private func resolvedApp(for agentId: String) -> String {
        appProvider?(agentId) ?? SynapseConfigStore.currentApp(for: agentId)
    }

    private func resolvedTerminal(for agentId: String) -> String {
        terminalProvider?(agentId) ?? SynapseConfigStore.currentTerminal(for: agentId)
    }

    private var hoveredAgentId: String?
    private var startTime: TimeInterval = CACurrentMediaTime()
    private var elapsed: CGFloat = 0.0
    private var burstProgress: [String: CGFloat] = [:]
    private var animTimer: Timer?
    private var trackingArea: NSTrackingArea?

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = 13
        layer?.masksToBounds = true
        layer?.borderColor = NSColor.white.withAlphaComponent(0.11).cgColor
        layer?.borderWidth = 0.9
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func layout() {
        super.layout()
        needsDisplay = true
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        if window != nil {
            startAnimation()
        } else {
            stopAnimation()
        }
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let old = trackingArea {
            removeTrackingArea(old)
        }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseMoved, .mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        trackingArea = area
    }

    func startAnimation() {
        guard animTimer == nil else { return }
        startTime = CACurrentMediaTime() - TimeInterval(elapsed)
        let t = Timer(timeInterval: 1.0 / 60.0, repeats: true) { [weak self] _ in
            guard let self else { return }
            // 单调递增真实时钟（绝不做 phase % 1.0 回绕），彻底消除非整数倍速脉冲的瞬移跳变
            self.elapsed = CGFloat(CACurrentMediaTime() - self.startTime)
            for key in Array(self.burstProgress.keys) {
                let next = (self.burstProgress[key] ?? 1.0) + 0.025
                if next >= 1.0 {
                    self.burstProgress.removeValue(forKey: key)
                } else {
                    self.burstProgress[key] = next
                }
            }
            self.needsDisplay = true
        }
        // 加入 .common RunLoop 模式，展开下拉菜单（eventTracking）时突触动画不卡顿、不暂停
        RunLoop.main.add(t, forMode: .common)
        animTimer = t
    }

    func stopAnimation() {
        animTimer?.invalidate()
        animTimer = nil
    }

    func triggerBurst(agentId: String? = nil) {
        if let agentId {
            burstProgress[agentId] = 0.01
        } else {
            for a in visibleAgents() {
                burstProgress[a.id] = 0.01
            }
        }
        needsDisplay = true
    }

    // MARK: - 响应式几何布局（窗口拉伸、全屏均保持精致比例）

    private func cardHalfWidth() -> CGFloat {
        min(104, max(82, bounds.width * 0.148))
    }

    private func cardHalfHeight() -> CGFloat {
        let count = visibleAgents().count
        let rowsPerSide = max(1, (count + 1) / 2)
        if rowsPerSide >= 4 {
            return min(21, max(16, (bounds.height - 56) / CGFloat(rowsPerSide * 2 + 2)))
        }
        if rowsPerSide == 3 {
            return min(24, max(19, (bounds.height - 54) / CGFloat(rowsPerSide * 2 + 2)))
        }
        return min(30, max(25, bounds.height * 0.125))
    }

    private func hubPoint() -> CGPoint {
        CGPoint(x: bounds.midX, y: bounds.midY + 8)
    }

    private func nodeCenters() -> [String: CGPoint] {
        let installed = visibleAgents()
        guard !installed.isEmpty else { return [:] }
        let w = bounds.width
        let h = bounds.height
        let halfW = cardHalfWidth()
        let halfH = cardHalfHeight()
        let marginX = max(18, min(58, w * 0.048))
        let leftX = marginX + halfW
        let rightX = w - marginX - halfW
        let midY = bounds.midY + 8
        let rowsPerSide = max(1, (installed.count + 1) / 2)
        let topY = rowsPerSide >= 3 ? min(h - halfH - 12, max(bounds.midY + 46, h * 0.84)) : max(bounds.midY + 34, h * 0.74)
        let botY = rowsPerSide >= 3 ? max(38 + halfH, min(bounds.midY - 32, h * 0.22)) : min(bounds.midY - 22, max(54, h * 0.30))

        // 按本机实际已安装的 Agent 数量动态对称排布
        if installed.count == 1 {
            return [installed[0].id: CGPoint(x: leftX, y: midY)]
        }
        if installed.count == 2 {
            return [
                installed[0].id: CGPoint(x: leftX, y: midY),
                installed[1].id: CGPoint(x: rightX, y: midY),
            ]
        }
        if installed.count == 3 {
            return [
                installed[0].id: CGPoint(x: leftX, y: topY),
                installed[1].id: CGPoint(x: rightX, y: midY),
                installed[2].id: CGPoint(x: leftX, y: botY),
            ]
        }
        var map: [String: CGPoint] = [:]
        let leftGroup = installed.enumerated().filter { $0.offset % 2 == 0 }.map(\.element)
        let rightGroup = installed.enumerated().filter { $0.offset % 2 == 1 }.map(\.element)
        func assignColumn(_ group: [AgentMeta], x: CGFloat) {
            if group.count == 1 {
                map[group[0].id] = CGPoint(x: x, y: midY)
                return
            }
            for (i, meta) in group.enumerated() {
                let frac = CGFloat(i) / CGFloat(max(1, group.count - 1))
                let y = topY - frac * (topY - botY)
                map[meta.id] = CGPoint(x: x, y: y)
            }
        }
        assignColumn(leftGroup, x: leftX)
        assignColumn(rightGroup, x: rightX)
        return map
    }

    private func nodeHitRect(center: CGPoint) -> CGRect {
        let hw = cardHalfWidth()
        let hh = cardHalfHeight()
        return CGRect(x: center.x - hw, y: center.y - hh, width: hw * 2, height: hh * 2)
    }

    private func modeColor(_ mode: String) -> NSColor {
        switch SynapseConfigStore.normalizeMode(mode) {
        case "app":
            return NSColor(calibratedRed: 0.22, green: 0.89, blue: 0.62, alpha: 1)
        case "tui":
            return NSColor(calibratedRed: 0.18, green: 0.80, blue: 0.90, alpha: 1)
        case "cli":
            return NSColor(calibratedRed: 0.56, green: 0.48, blue: 1.00, alpha: 1)
        case "acp":
            return NSColor(calibratedRed: 0.24, green: 0.78, blue: 1.00, alpha: 1)
        default:
            return NSColor(calibratedRed: 0.98, green: 0.72, blue: 0.24, alpha: 1)
        }
    }

    // MARK: - 鼠标交互

    override func mouseMoved(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        let hit = hitTestAgent(at: pt)
        if hit != hoveredAgentId {
            hoveredAgentId = hit
            if hit != nil {
                NSCursor.pointingHand.set()
            } else {
                NSCursor.arrow.set()
            }
            needsDisplay = true
        }
    }

    override func mouseExited(with event: NSEvent) {
        if hoveredAgentId != nil {
            hoveredAgentId = nil
            NSCursor.arrow.set()
            needsDisplay = true
        }
    }

    override func mouseDown(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        guard let agentId = hitTestAgent(at: pt) else { return }
        selectedAgentId = agentId
        triggerBurst(agentId: agentId)
        if event.clickCount >= 2 {
            onCycleAgentMode?(agentId)
        } else {
            onSelectAgent?(agentId)
        }
    }

    private func hitTestAgent(at pt: CGPoint) -> String? {
        for (id, center) in nodeCenters() {
            if nodeHitRect(center: center).contains(pt) {
                return id
            }
        }
        return nil
    }

    // MARK: - 绘制神经突触网络

    override func draw(_ dirtyRect: NSRect) {
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        let rect = bounds
        guard rect.width > 120, rect.height > 100 else { return }

        ctx.saveGState()

        // 1. 黑曜石深邃渐变底板
        let bgColors = [
            NSColor(calibratedRed: 0.055, green: 0.068, blue: 0.098, alpha: 1).cgColor,
            NSColor(calibratedRed: 0.036, green: 0.044, blue: 0.065, alpha: 1).cgColor,
        ] as CFArray
        if let grad = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: bgColors, locations: [0, 1]) {
            ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: rect.maxY), end: CGPoint(x: rect.maxX, y: 0), options: [])
        }

        // 2. 中心辐射辉光与响应式同心神经场
        let hub = hubPoint()
        let hubAccent = permissionsReady
            ? NSColor(calibratedRed: 0.22, green: 0.89, blue: 0.62, alpha: 1)
            : NSColor(calibratedRed: 0.98, green: 0.70, blue: 0.22, alpha: 1)

        let auraRadius = min(rect.width * 0.34, max(145, rect.height * 0.85))
        let auraColors = [
            hubAccent.withAlphaComponent(0.18).cgColor,
            hubAccent.withAlphaComponent(0.04).cgColor,
            NSColor.clear.cgColor,
        ] as CFArray
        if let aura = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: auraColors, locations: [0, 0.48, 1]) {
            ctx.drawRadialGradient(aura, startCenter: hub, startRadius: 4, endCenter: hub, endRadius: auraRadius, options: [])
        }

        let ringBase = min(rect.height * 0.45, rect.width * 0.22)
        for mult in [0.46, 0.86, 1.32] {
            let r = ringBase * mult
            ctx.setStrokeColor(NSColor.white.withAlphaComponent(0.045).cgColor)
            ctx.setLineWidth(0.8)
            ctx.strokeEllipse(in: CGRect(x: hub.x - r, y: hub.y - r, width: r * 2, height: r * 2))
        }

        // 细微点阵
        ctx.setFillColor(NSColor.white.withAlphaComponent(0.04).cgColor)
        var gx: CGFloat = 18
        while gx < rect.width {
            var gy: CGFloat = 24
            while gy < rect.height - 8 {
                ctx.fillEllipse(in: CGRect(x: gx, y: gy, width: 1.4, height: 1.4))
                gy += 24
            }
            gx += 24
        }

        let centers = nodeCenters()
        let halfW = cardHalfWidth()

        // 3. 仅绘制本机已安装且未禁用的 Agent 的主突触轴突
        let activeAgents = visibleAgents()
        for (idx, meta) in activeAgents.enumerated() {
            guard let target = centers[meta.id] else { continue }
            let mode = resolvedMode(for: meta.id)
            let color = modeColor(mode)
            let isSelected = (selectedAgentId == meta.id)
            let isHovered = (hoveredAgentId == meta.id)
            let burst = burstProgress[meta.id]

            let isLeft = target.x < hub.x
            let anchor = CGPoint(x: target.x + (isLeft ? halfW : -halfW), y: target.y)
            let c1 = CGPoint(x: hub.x + (anchor.x - hub.x) * 0.42, y: hub.y)
            let c2 = CGPoint(x: hub.x + (anchor.x - hub.x) * 0.58, y: anchor.y)

            let path = CGMutablePath()
            path.move(to: hub)
            path.addCurve(to: anchor, control1: c1, control2: c2)

            ctx.saveGState()
            if mode == "notify" {
                ctx.setLineDash(phase: -elapsed * 14.0, lengths: [5, 5])
            }
            ctx.addPath(path)
            ctx.setStrokeColor(color.withAlphaComponent(isSelected || isHovered ? 0.32 : 0.14).cgColor)
            ctx.setLineWidth(isSelected ? 7.0 : 4.5)
            ctx.setLineCap(.round)
            ctx.strokePath()

            ctx.addPath(path)
            ctx.setStrokeColor(color.withAlphaComponent(isSelected || isHovered ? 0.95 : 0.58).cgColor)
            ctx.setLineWidth(isSelected ? 2.2 : 1.5)
            ctx.strokePath()
            ctx.restoreGState()

            // 固定通道匀速（悬停/选中只增强光晕和尾迹，不改速率，悬停时也绝不跳变）
            let speed: CGFloat = (mode == "cli" || mode == "acp") ? 0.36 : (mode == "app" ? 0.28 : 0.20)
            let seed = CGFloat(idx) * 0.21

            // 1) 下行派单/唤醒脉冲（中枢 → Agent）：带渐隐流光尾迹
            let tOut = (elapsed * speed + seed).truncatingRemainder(dividingBy: 1.0)
            drawCometPulse(
                ctx: ctx,
                t: tOut,
                direction: 1.0,
                p0: hub, p1: c1, p2: c2, p3: anchor,
                color: color,
                headRadius: isSelected ? 3.4 : 2.7,
                tailSteps: isSelected ? 6 : 4,
                tailSpan: isSelected ? 0.14 : 0.10,
                alpha: isSelected || isHovered ? 0.96 : 0.78
            )

            // 2) 上行状态/回传脉冲（Agent → 中枢）：错开相位、柔和亮青白尾迹，体现双向神经总线
            let tIn = 1.0 - ((elapsed * speed * 0.85 + seed + 0.52).truncatingRemainder(dividingBy: 1.0))
            let returnColor = color.blended(withFraction: 0.48, of: .white) ?? color
            drawCometPulse(
                ctx: ctx,
                t: tIn,
                direction: -1.0,
                p0: hub, p1: c1, p2: c2, p3: anchor,
                color: returnColor,
                headRadius: isSelected ? 2.9 : 2.2,
                tailSteps: isSelected ? 5 : 4,
                tailSpan: isSelected ? 0.12 : 0.085,
                alpha: isSelected || isHovered ? 0.88 : 0.62
            )

            // 3) 交互爆闪（点击/切换通道时双向对冲光波）
            if let b = burst {
                drawCometPulse(
                    ctx: ctx,
                    t: b,
                    direction: 1.0,
                    p0: hub, p1: c1, p2: c2, p3: anchor,
                    color: .white,
                    headRadius: 4.6 * (1.0 - b * 0.35),
                    tailSteps: 5,
                    tailSpan: 0.15,
                    alpha: 1.0 - b * 0.65
                )
            }
        }

        // 4. 实时活跃跨 Agent 通信流：严格经由中心 SYNAPSE 中枢路由（Caller → 中枢 → Target），不跨节点直连
        for task in activeTasks.prefix(3) {
            guard let fromCenter = centers[task.callerAgent],
                  let toCenter = centers[task.targetAgent] else { continue }
            let cyan = NSColor(calibratedRed: 0.30, green: 0.88, blue: 1.0, alpha: 1)

            func axonCurve(for center: CGPoint) -> (anchor: CGPoint, c1: CGPoint, c2: CGPoint) {
                let isLeft = center.x < hub.x
                let anchor = CGPoint(x: center.x + (isLeft ? halfW : -halfW), y: center.y)
                let c1 = CGPoint(x: hub.x + (anchor.x - hub.x) * 0.42, y: hub.y)
                let c2 = CGPoint(x: hub.x + (anchor.x - hub.x) * 0.58, y: anchor.y)
                return (anchor, c1, c2)
            }

            let src = axonCurve(for: fromCenter)
            let dst = axonCurve(for: toCenter)

            // 点亮 Caller → Hub 与 Hub → Target 两条中枢突触通路
            for seg in [src, dst] {
                let p = CGMutablePath()
                p.move(to: hub)
                p.addCurve(to: seg.anchor, control1: seg.c1, control2: seg.c2)
                ctx.saveGState()
                ctx.addPath(p)
                ctx.setStrokeColor(cyan.withAlphaComponent(0.36).cgColor)
                ctx.setLineWidth(6.0)
                ctx.setLineCap(.round)
                ctx.strokePath()
                ctx.addPath(p)
                ctx.setStrokeColor(cyan.withAlphaComponent(0.92).cgColor)
                ctx.setLineWidth(2.0)
                ctx.strokePath()
                ctx.restoreGState()
            }

            // 前半程（0..0.5）：高能彗星光流从 Caller 涌入中心 SYNAPSE；后半程（0.5..1.0）：从中枢射向 Target
            let cycle = (elapsed * 0.42).truncatingRemainder(dividingBy: 1.0)
            if cycle < 0.5 {
                let u = cycle * 2.0 // 0 -> 1: anchor -> hub
                drawCometPulse(
                    ctx: ctx,
                    t: 1.0 - u,
                    direction: -1.0,
                    p0: hub, p1: src.c1, p2: src.c2, p3: src.anchor,
                    color: cyan,
                    headRadius: 4.2,
                    tailSteps: 6,
                    tailSpan: 0.18,
                    alpha: 1.0
                )
            } else {
                let u = (cycle - 0.5) * 2.0 // 0 -> 1: hub -> anchor
                drawCometPulse(
                    ctx: ctx,
                    t: u,
                    direction: 1.0,
                    p0: hub, p1: dst.c1, p2: dst.c2, p3: dst.anchor,
                    color: cyan,
                    headRadius: 4.2,
                    tailSteps: 6,
                    tailSpan: 0.18,
                    alpha: 1.0
                )
            }
        }

        // 5. 中心神经核 + 本机已安装 Agent 节点 + 底部提示图例
        drawHubCore(ctx: ctx, center: hub, accent: hubAccent)
        for meta in activeAgents {
            guard let center = centers[meta.id] else { continue }
            drawAgentNode(ctx: ctx, meta: meta, center: center)
        }
        drawFooterBar(ctx: ctx, rect: rect)
        ctx.restoreGState()
    }

    private func drawHubCore(ctx: CGContext, center: CGPoint, accent: NSColor) {
        let pulse = 1.0 + sin(elapsed * 2.2) * 0.08
        let outerR: CGFloat = 30 * pulse
        ctx.setFillColor(accent.withAlphaComponent(0.14).cgColor)
        ctx.fillEllipse(in: CGRect(x: center.x - outerR, y: center.y - outerR, width: outerR * 2, height: outerR * 2))

        // 中枢神经突触扩散涟漪（柔和呼吸波纹，连续无跳变）
        let rippleProgress = (elapsed * 0.32).truncatingRemainder(dividingBy: 1.0)
        let rippleR = 23.0 + rippleProgress * 32.0
        let rippleAlpha = (1.0 - rippleProgress) * (1.0 - rippleProgress) * 0.34
        ctx.setStrokeColor(accent.withAlphaComponent(rippleAlpha).cgColor)
        ctx.setLineWidth(1.2)
        ctx.strokeEllipse(in: CGRect(x: center.x - rippleR, y: center.y - rippleR, width: rippleR * 2, height: rippleR * 2))

        let coreR: CGFloat = 23
        let coreRect = CGRect(x: center.x - coreR, y: center.y - coreR, width: coreR * 2, height: coreR * 2)
        ctx.setFillColor(NSColor(calibratedRed: 0.09, green: 0.11, blue: 0.15, alpha: 0.96).cgColor)
        ctx.fillEllipse(in: coreRect)
        ctx.setStrokeColor(accent.withAlphaComponent(0.92).cgColor)
        ctx.setLineWidth(1.8)
        ctx.strokeEllipse(in: coreRect)

        let pts = [
            CGPoint(x: center.x, y: center.y + 8),
            CGPoint(x: center.x - 8, y: center.y - 5),
            CGPoint(x: center.x + 8, y: center.y - 5),
        ]
        ctx.setStrokeColor(accent.withAlphaComponent(0.72).cgColor)
        ctx.setLineWidth(1.2)
        for i in 0..<pts.count {
            let next = pts[(i + 1) % pts.count]
            ctx.move(to: pts[i])
            ctx.addLine(to: next)
        }
        ctx.strokePath()
        for p in pts {
            ctx.setFillColor(accent.cgColor)
            ctx.fillEllipse(in: CGRect(x: p.x - 2.6, y: p.y - 2.6, width: 5.2, height: 5.2))
        }

        let hubTitle = "SYNAPSE"
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 9.5, weight: .bold),
            .foregroundColor: accent.withAlphaComponent(0.92),
        ]
        let size = hubTitle.size(withAttributes: attrs)
        hubTitle.draw(at: CGPoint(x: center.x - size.width / 2, y: center.y - coreR - 15), withAttributes: attrs)
    }

    private func drawAgentNode(ctx: CGContext, meta: AgentMeta, center: CGPoint) {
        let mode = resolvedMode(for: meta.id)
        let appName = resolvedApp(for: meta.id)
        let color = modeColor(mode)
        let isSelected = (selectedAgentId == meta.id)
        let isHovered = (hoveredAgentId == meta.id)

        let box = nodeHitRect(center: center)
        let rPath = CGPath(roundedRect: box, cornerWidth: 11, cornerHeight: 11, transform: nil)

        ctx.saveGState()
        if isSelected {
            ctx.setShadow(offset: .zero, blur: 12, color: color.withAlphaComponent(0.42).cgColor)
        }
        ctx.addPath(rPath)
        ctx.setFillColor(NSColor(calibratedRed: 0.11, green: 0.125, blue: 0.165, alpha: isSelected ? 0.96 : 0.88).cgColor)
        ctx.fillPath()
        ctx.restoreGState()

        ctx.addPath(rPath)
        ctx.setStrokeColor(color.withAlphaComponent(isSelected ? 0.95 : (isHovered ? 0.72 : 0.35)).cgColor)
        ctx.setLineWidth(isSelected ? 1.7 : 1.0)
        ctx.strokePath()

        let badgeCenter = CGPoint(x: box.minX + 24, y: box.midY)
        if let appIcon = AgentIconResolver.icon(for: meta.id, appName: appName) {
            let iconRect = CGRect(x: badgeCenter.x - 15, y: badgeCenter.y - 15, width: 30, height: 30)
            appIcon.draw(in: iconRect, from: .zero, operation: .sourceOver, fraction: 1.0)
        } else {
            let badgeRect = CGRect(x: badgeCenter.x - 13, y: badgeCenter.y - 13, width: 26, height: 26)
            ctx.setFillColor(color.withAlphaComponent(0.18).cgColor)
            ctx.fillEllipse(in: badgeRect)
            ctx.setStrokeColor(color.withAlphaComponent(0.85).cgColor)
            ctx.setLineWidth(1.2)
            ctx.strokeEllipse(in: badgeRect)

            let glyphAttrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.systemFont(ofSize: meta.glyph.count > 1 ? 10.5 : 12, weight: .bold),
                .foregroundColor: color,
            ]
            let gSize = meta.glyph.size(withAttributes: glyphAttrs)
            meta.glyph.draw(at: CGPoint(x: badgeCenter.x - gSize.width / 2, y: badgeCenter.y - gSize.height / 2), withAttributes: glyphAttrs)
        }

        let textMaxW = box.width - 54
        let para = NSMutableParagraphStyle()
        para.lineBreakMode = .byTruncatingTail

        let nameAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12.5, weight: .semibold),
            .foregroundColor: NSColor.white,
            .paragraphStyle: para,
        ]
        (meta.title as NSString).draw(in: CGRect(x: box.minX + 46, y: box.midY + 1, width: textMaxW, height: 17), withAttributes: nameAttrs)

        let modeText: String
        if mode == "app" {
            modeText = "\(L10n.modeShort(mode, lang: lang)) · \(appName)"
        } else if mode == "tui" {
            modeText = "\(L10n.modeShort(mode, lang: lang)) · \(resolvedTerminal(for: meta.id))"
        } else {
            modeText = L10n.modeLabel(mode, lang: lang)
        }
        let subAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 10.2, weight: .medium),
            .foregroundColor: color.withAlphaComponent(0.92),
            .paragraphStyle: para,
        ]
        (modeText as NSString).draw(in: CGRect(x: box.minX + 46, y: box.midY - 15, width: textMaxW, height: 15), withAttributes: subAttrs)
    }

    /// 绘制带渐隐流光尾迹的双向神经脉冲（direction: +1 为中枢→Agent，-1 为 Agent→中枢）
    private func drawCometPulse(
        ctx: CGContext,
        t: CGFloat,
        direction: CGFloat,
        p0: CGPoint,
        p1: CGPoint,
        p2: CGPoint,
        p3: CGPoint,
        color: NSColor,
        headRadius: CGFloat,
        tailSteps: Int,
        tailSpan: CGFloat,
        alpha: CGFloat
    ) {
        // 两端柔和淡入淡出，避免光点生硬闪现/截断
        let edgeFade = min(1.0, min(t / 0.08, (1.0 - t) / 0.08))
        guard edgeFade > 0.01 else { return }
        let effAlpha = alpha * edgeFade

        // 尾部由远及近绘制，形成柔和渐隐流光拖尾
        if tailSteps > 0 {
            for s in stride(from: tailSteps, through: 1, by: -1) {
                let frac = CGFloat(s) / CGFloat(tailSteps)
                let tt = t - direction * frac * tailSpan
                guard tt >= 0.0 && tt <= 1.0 else { continue }
                let pt = cubicPoint(t: tt, p0: p0, p1: p1, p2: p2, p3: p3)
                let r = headRadius * (1.0 - frac * 0.65)
                let a = effAlpha * (1.0 - frac) * 0.55
                ctx.setFillColor(color.withAlphaComponent(a).cgColor)
                ctx.fillEllipse(in: CGRect(x: pt.x - r, y: pt.y - r, width: r * 2, height: r * 2))
            }
        }

        let headPt = cubicPoint(t: t, p0: p0, p1: p1, p2: p2, p3: p3)
        drawPulseOrb(ctx: ctx, pt: headPt, color: color, radius: headRadius, alpha: effAlpha)
    }

    private func drawPulseOrb(ctx: CGContext, pt: CGPoint, color: NSColor, radius: CGFloat, alpha: CGFloat) {
        let glowR = radius * 2.4
        ctx.setFillColor(color.withAlphaComponent(alpha * 0.28).cgColor)
        ctx.fillEllipse(in: CGRect(x: pt.x - glowR, y: pt.y - glowR, width: glowR * 2, height: glowR * 2))
        ctx.setFillColor(color.withAlphaComponent(alpha).cgColor)
        ctx.fillEllipse(in: CGRect(x: pt.x - radius, y: pt.y - radius, width: radius * 2, height: radius * 2))
    }

    private func drawFooterBar(ctx: CGContext, rect: CGRect) {
        let hint = L10n.t(
            "单击节点定位配置 · 双击节点快速切换通道",
            "Click node to focus · Double-click to cycle channel",
            lang: lang
        )
        let hintAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 10, weight: .regular),
            .foregroundColor: NSColor.white.withAlphaComponent(0.46),
        ]
        hint.draw(at: CGPoint(x: 12, y: 7), withAttributes: hintAttrs)

        let items: [(String, NSColor)] = SynapseConfigStore.allAvailableModesAcrossInstalledAgents().map { m in
            (L10n.modeLabel(m, lang: lang), modeColor(m))
        }
        var rightX = rect.width - 12
        let legAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 10, weight: .medium),
            .foregroundColor: NSColor.white.withAlphaComponent(0.68),
        ]
        for (label, color) in items.reversed() {
            let sz = label.size(withAttributes: legAttrs)
            rightX -= sz.width
            label.draw(at: CGPoint(x: rightX, y: 7), withAttributes: legAttrs)
            rightX -= 11
            ctx.setFillColor(color.cgColor)
            ctx.fillEllipse(in: CGRect(x: rightX, y: 10, width: 6, height: 6))
            rightX -= 12
        }
    }

    private func cubicPoint(t: CGFloat, p0: CGPoint, p1: CGPoint, p2: CGPoint, p3: CGPoint) -> CGPoint {
        let u = 1 - t
        let tt = t * t
        let uu = u * u
        let uuu = uu * u
        let ttt = tt * t
        return CGPoint(
            x: uuu * p0.x + 3 * uu * t * p1.x + 3 * u * tt * p2.x + ttt * p3.x,
            y: uuu * p0.y + 3 * uu * t * p1.y + 3 * u * tt * p2.y + ttt * p3.y
        )
    }

    private func quadPoint(t: CGFloat, p0: CGPoint, p1: CGPoint, p2: CGPoint) -> CGPoint {
        let u = 1 - t
        return CGPoint(
            x: u * u * p0.x + 2 * u * t * p1.x + t * t * p2.x,
            y: u * u * p0.y + 2 * u * t * p1.y + t * t * p2.y
        )
    }
}
