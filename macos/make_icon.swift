// Draws the Sessions Bridge logo and writes AppIcon.icns, or a single PNG.
//   swift make_icon.swift AppIcon.icns
//   swift make_icon.swift logo.png 512
//
// The mark: a suspension bridge with a session, drawn as a speech bubble, rising over the span.
import AppKit

func color(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255, green: CGFloat((hex >> 8) & 0xFF) / 255, blue: CGFloat(hex & 0xFF) / 255, alpha: alpha)
}

func render(pixels: Int) -> Data {
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    let ctx = CGContext(data: nil, width: pixels, height: pixels, bitsPerComponent: 8, bytesPerRow: 0, space: space,
                        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    let small = pixels <= 64
    let tiny = pixels <= 32
    // Unit square with y pointing down. macOS icons leave a margin; tiny ones need the room.
    let margin: CGFloat = tiny ? 0.04 : 0.0977
    let side = CGFloat(pixels) * (1 - margin * 2)
    ctx.translateBy(x: CGFloat(pixels) * margin, y: CGFloat(pixels) * (1 - margin))
    ctx.scaleBy(x: side, y: -side)

    let plate = CGPath(roundedRect: CGRect(x: 0, y: 0, width: 1, height: 1), cornerWidth: 0.225, cornerHeight: 0.225, transform: nil)
    if !small {
        ctx.saveGState()
        ctx.setShadow(offset: CGSize(width: 0, height: -CGFloat(pixels) * 0.01), blur: CGFloat(pixels) * 0.022, color: color(0x000000, 0.32))
        ctx.addPath(plate)
        ctx.setFillColor(color(0xC4361A))
        ctx.fillPath()
        ctx.restoreGState()
    }
    ctx.addPath(plate)
    ctx.clip()

    func gradient(_ top: UInt32, _ bottom: UInt32, from: CGFloat, to: CGFloat) {
        ctx.saveGState()
        ctx.clip(to: CGRect(x: 0, y: from, width: 1, height: to - from))
        let g = CGGradient(colorsSpace: space, colors: [color(top), color(bottom)] as CFArray, locations: [0, 1])!
        ctx.drawLinearGradient(g, start: CGPoint(x: 0, y: from), end: CGPoint(x: 0, y: to), options: [])
        ctx.restoreGState()
    }
    let water: CGFloat = 0.745
    gradient(0xE9593A, 0xC4361A, from: 0, to: water)
    gradient(0x1C4745, 0x0F2A2B, from: water, to: 1)

    let paint = color(0xFBF7EC)
    let deck: CGFloat = 0.615
    let peak: CGFloat = 0.225
    let left: CGFloat = 0.27, right: CGFloat = 0.73
    let low: CGFloat = 0.545

    func cable(_ x: CGFloat) -> CGFloat {
        if x < left || x > right {
            let t = x < left ? (x + 0.05) / (left + 0.05) : (1.05 - x) / (1.05 - right)
            return deck - (deck - peak) * pow(max(0, t), 1.6)
        }
        let u = (x - 0.5) / (right - 0.5)
        return low - (low - peak) * u * u
    }

    ctx.setStrokeColor(paint)
    ctx.setFillColor(paint)
    if pixels >= 128 {
        ctx.setLineWidth(0.009)
        for i in 1..<20 {
            let x = CGFloat(i) / 20
            if abs(x - left) < 0.045 || abs(x - right) < 0.045 { continue }
            ctx.move(to: CGPoint(x: x, y: cable(x)))
            ctx.addLine(to: CGPoint(x: x, y: deck))
        }
        ctx.setStrokeColor(color(0xFBF7EC, 0.72))
        ctx.strokePath()
        ctx.setStrokeColor(paint)
    }
    let path = CGMutablePath()
    path.move(to: CGPoint(x: -0.05, y: cable(-0.05)))
    for i in -9...210 { path.addLine(to: CGPoint(x: CGFloat(i) / 200, y: cable(CGFloat(i) / 200))) }
    ctx.addPath(path)
    ctx.setLineWidth(tiny ? 0.062 : (small ? 0.044 : 0.03))
    ctx.setLineJoin(.round)
    ctx.strokePath()

    let deckHeight: CGFloat = tiny ? 0.07 : 0.055
    ctx.fill(CGRect(x: 0, y: deck, width: 1, height: deckHeight))

    // Towers step in as they rise.
    let half: CGFloat = tiny ? 0.046 : 0.036
    for x in [left, right] {
        ctx.fill(CGRect(x: x - half, y: 0.46, width: half * 2, height: water + 0.045 - 0.46))
        ctx.fill(CGRect(x: x - half * 0.78, y: peak - 0.035, width: half * 1.56, height: 0.46 - peak + 0.036))
    }

    // The session. At 16 pixels there is only room for the bridge.
    if pixels > 16 {
        let c = CGPoint(x: 0.5, y: 0.265)
        let r: CGFloat = tiny ? 0.125 : 0.116
        ctx.fillEllipse(in: CGRect(x: c.x - r, y: c.y - r, width: r * 2, height: r * 2))
        func rim(_ degrees: CGFloat) -> CGPoint {
            CGPoint(x: c.x + r * cos(degrees * .pi / 180), y: c.y + r * sin(degrees * .pi / 180))
        }
        let tip = CGPoint(x: c.x - r * 1.0, y: c.y + r * 1.04)
        let tail = CGMutablePath()
        tail.move(to: rim(160))
        tail.addQuadCurve(to: tip, control: CGPoint(x: c.x - r * 0.82, y: c.y + r * 0.76))
        tail.addQuadCurve(to: rim(104), control: CGPoint(x: c.x - r * 0.56, y: c.y + r * 1.05))
        tail.addLine(to: c)
        tail.closeSubpath()
        ctx.addPath(tail)
        ctx.fillPath()
    }

    if !small {
        // Reflections under the towers
        ctx.setLineCap(.round)
        ctx.setLineWidth(0.014)
        ctx.setStrokeColor(color(0xFBF7EC, 0.34))
        for (x, y, w) in [(left, 0.835, 0.13), (right, 0.835, 0.13), (left, 0.885, 0.07), (right, 0.885, 0.07)] as [(CGFloat, CGFloat, CGFloat)] {
            ctx.move(to: CGPoint(x: x - w / 2, y: y))
            ctx.addLine(to: CGPoint(x: x + w / 2, y: y))
        }
        ctx.strokePath()
    }
    return NSBitmapImageRep(cgImage: ctx.makeImage()!).representation(using: .png, properties: [:])!
}

let args = CommandLine.arguments
let out = URL(fileURLWithPath: args.count > 1 ? args[1] : "AppIcon.icns")
if out.pathExtension == "png" {
    try render(pixels: args.count > 2 ? Int(args[2]) ?? 1024 : 1024).write(to: out)
} else {
    let set = FileManager.default.temporaryDirectory.appendingPathComponent("SessionsBridge-\(UUID().uuidString).iconset")
    try FileManager.default.createDirectory(at: set, withIntermediateDirectories: true)
    for base in [16, 32, 128, 256, 512] {
        try render(pixels: base).write(to: set.appendingPathComponent("icon_\(base)x\(base).png"))
        try render(pixels: base * 2).write(to: set.appendingPathComponent("icon_\(base)x\(base)@2x.png"))
    }
    let tool = Process()
    tool.executableURL = URL(fileURLWithPath: "/usr/bin/iconutil")
    tool.arguments = ["-c", "icns", set.path, "-o", out.path]
    try tool.run()
    tool.waitUntilExit()
    try? FileManager.default.removeItem(at: set)
    guard tool.terminationStatus == 0 else { exit(1) }
}
print("Generated \(out.path)")
