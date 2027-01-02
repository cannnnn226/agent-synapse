import AppKit
import CoreGraphics
import Foundation

// 生成 1024x1024 的 AgentSynapse 图标 PNG（方案 B · 神经总线中枢：与主界面突触画布同源）
let size = 1024
let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil,
    pixelsWide: size,
    pixelsHigh: size,
    bitsPerSample: 8,
    samplesPerPixel: 4,
    hasAlpha: true,
    isPlanar: false,
    colorSpaceName: .deviceRGB,
    bytesPerRow: 0,
    bitsPerPixel: 0
)!

NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
let ctx = NSGraphicsContext.current!.cgContext
ctx.setAllowsAntialiasing(true)
ctx.setShouldAntialias(true)
ctx.interpolationQuality = .high

func color(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1.0) -> CGColor {
    CGColor(colorSpace: CGColorSpaceCreateDeviceRGB(), components: [r, g, b, a])!
}

func drawLinearGradient(_ ctx: CGContext, colors: [CGColor], locations: [CGFloat], start: CGPoint, end: CGPoint) {
    let grad = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: colors as CFArray, locations: locations)!
    ctx.drawLinearGradient(grad, start: start, end: end, options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
}

func drawRadialGradient(_ ctx: CGContext, colors: [CGColor], locations: [CGFloat], center: CGPoint, startR: CGFloat = 0, endR: CGFloat) {
    let grad = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: colors as CFArray, locations: locations)!
    ctx.drawRadialGradient(grad, startCenter: center, startRadius: startR, endCenter: center, endRadius: endR, options: [.drawsAfterEndLocation])
}

func drawGlowingOrb(_ ctx: CGContext, center: CGPoint, radius: CGFloat, core: CGColor, glow: CGColor, blur: CGFloat = 24) {
    ctx.saveGState()
    ctx.setShadow(offset: .zero, blur: blur, color: glow)
    let r = CGRect(x: center.x - radius, y: center.y - radius, width: radius * 2, height: radius * 2)
    ctx.addEllipse(in: r)
    ctx.clip()
    drawRadialGradient(
        ctx,
        colors: [color(1, 1, 1, 0.98), core, glow],
        locations: [0.0, 0.48, 1.0],
        center: CGPoint(x: center.x - radius * 0.22, y: center.y + radius * 0.25),
        endR: radius * 1.25
    )
    ctx.restoreGState()
}

func cubicPt(_ t: CGFloat, _ p0: CGPoint, _ p1: CGPoint, _ p2: CGPoint, _ p3: CGPoint) -> CGPoint {
    let u = 1 - t
    return CGPoint(
        x: u * u * u * p0.x + 3 * u * u * t * p1.x + 3 * u * t * t * p2.x + t * t * t * p3.x,
        y: u * u * u * p0.y + 3 * u * u * t * p1.y + 3 * u * t * t * p2.y + t * t * t * p3.y
    )
}

let rect = CGRect(x: 0, y: 0, width: size, height: size)
let iconRect = rect.insetBy(dx: 72, dy: 72)
let squircle = CGPath(roundedRect: iconRect, cornerWidth: 204, cornerHeight: 204, transform: nil)

ctx.saveGState()
ctx.addPath(squircle)
ctx.clip()

// 深空曜石渐变底板
drawLinearGradient(
    ctx,
    colors: [color(0.08, 0.11, 0.18, 1), color(0.035, 0.045, 0.075, 1)],
    locations: [0, 1],
    start: CGPoint(x: iconRect.minX, y: iconRect.maxY),
    end: CGPoint(x: iconRect.maxX, y: iconRect.minY)
)

let c = CGPoint(x: iconRect.midX, y: iconRect.midY)

// 中心能量场辉光
drawRadialGradient(
    ctx,
    colors: [color(0.22, 0.92, 0.68, 0.42), color(0.36, 0.50, 1.0, 0.12), color(0, 0, 0, 0)],
    locations: [0, 0.52, 1],
    center: c,
    endR: 440
)

// 同心神经波场环
for r in [145.0, 245.0, 345.0] as [CGFloat] {
    ctx.setStrokeColor(color(1, 1, 1, 0.06))
    ctx.setLineWidth(3)
    ctx.strokeEllipse(in: CGRect(x: c.x - r, y: c.y - r, width: r * 2, height: r * 2))
}

// 4 条 S 型神经突触轴突从中心向四角舒展（对应多 Agent 互联网络）
let branches: [(CGPoint, CGColor, CGFloat)] = [
    (CGPoint(x: c.x - 255, y: c.y + 195), color(0.22, 0.92, 0.66, 1), 0.58), // 左上 翡翠绿
    (CGPoint(x: c.x + 255, y: c.y + 195), color(0.26, 0.80, 1.0, 1), 0.52),  // 右上 天蓝
    (CGPoint(x: c.x - 255, y: c.y - 195), color(0.22, 0.90, 0.76, 1), 0.72), // 左下 青绿
    (CGPoint(x: c.x + 255, y: c.y - 195), color(0.58, 0.48, 1.0, 1), 0.48),  // 右下 紫罗兰
]

for (endPt, col, pulseT) in branches {
    let c1 = CGPoint(x: c.x + (endPt.x - c.x) * 0.44, y: c.y)
    let c2 = CGPoint(x: c.x + (endPt.x - c.x) * 0.56, y: endPt.y)

    let p = CGMutablePath()
    p.move(to: c)
    p.addCurve(to: endPt, control1: c1, control2: c2)

    // 外柔光
    ctx.saveGState()
    ctx.setLineCap(.round)
    ctx.setLineWidth(30)
    ctx.setShadow(offset: .zero, blur: 24, color: col)
    ctx.setStrokeColor(col.copy(alpha: 0.34)!)
    ctx.addPath(p)
    ctx.strokePath()
    ctx.restoreGState()

    // 核心亮脉
    ctx.saveGState()
    ctx.setLineCap(.round)
    ctx.setLineWidth(12)
    ctx.setStrokeColor(col)
    ctx.addPath(p)
    ctx.strokePath()
    ctx.setLineWidth(4.5)
    ctx.setStrokeColor(color(1, 1, 1, 0.72))
    ctx.addPath(p)
    ctx.strokePath()
    ctx.restoreGState()

    // 流动光脉冲球
    let orbPt = cubicPt(pulseT, c, c1, c2, endPt)
    drawGlowingOrb(ctx, center: orbPt, radius: 18, core: color(1, 1, 1, 1), glow: col, blur: 22)

    // 末端神经节点
    drawGlowingOrb(ctx, center: endPt, radius: 42, core: col, glow: col, blur: 26)
    ctx.setStrokeColor(color(1, 1, 1, 0.55))
    ctx.setLineWidth(4)
    ctx.strokeEllipse(in: CGRect(x: endPt.x - 42, y: endPt.y - 42, width: 84, height: 84))
}

// 沿用 SynapseCanvasView.drawHubCore 的就绪配色，放大中枢和节点以便缩小后辨认。
let accent = NSColor(calibratedRed: 0.22, green: 0.89, blue: 0.62, alpha: 1)
let coreR: CGFloat = 124
let coreRect = CGRect(x: c.x - coreR, y: c.y - coreR, width: coreR * 2, height: coreR * 2)
ctx.saveGState()
ctx.setShadow(offset: .zero, blur: 36, color: accent.withAlphaComponent(0.8).cgColor)
ctx.setFillColor(NSColor(calibratedRed: 0.09, green: 0.11, blue: 0.15, alpha: 1).cgColor)
ctx.fillEllipse(in: coreRect)
ctx.restoreGState()

ctx.setLineWidth(10)
ctx.setStrokeColor(accent.withAlphaComponent(0.92).cgColor)
ctx.strokeEllipse(in: coreRect)

// 等边三角形的重心与圆心重合，先连线再用实心节点盖住接缝。
let halfSide: CGFloat = 50
let height = halfSide * sqrt(3)
let nodes = [
    CGPoint(x: c.x, y: c.y + 2 * height / 3),
    CGPoint(x: c.x - halfSide, y: c.y - height / 3),
    CGPoint(x: c.x + halfSide, y: c.y - height / 3),
]
ctx.setLineWidth(9)
ctx.setStrokeColor(accent.withAlphaComponent(0.72).cgColor)
ctx.addLines(between: nodes)
ctx.closePath()
ctx.strokePath()

let nodeR: CGFloat = 19
ctx.setFillColor(accent.cgColor)
for node in nodes {
    ctx.fillEllipse(in: CGRect(x: node.x - nodeR, y: node.y - nodeR, width: nodeR * 2, height: nodeR * 2))
}

ctx.restoreGState()

// 外轮廓玻璃细边
ctx.addPath(squircle)
ctx.setStrokeColor(color(0.65, 0.94, 1.0, 0.25))
ctx.setLineWidth(6)
ctx.strokePath()

NSGraphicsContext.restoreGraphicsState()
let outURL = URL(fileURLWithPath: CommandLine.arguments[1])
try! rep.representation(using: .png, properties: [:])!.write(to: outURL)
