import SwiftUI

/// Geometry of the bridge in a given canvas size, shared by every layer drawn on it.
private struct BridgeGeometry {
    let size: CGSize

    /// The bridge keeps its proportions in any frame; a taller one only gains sky and water.
    var unit: CGFloat { min(size.height, size.width * 0.44) }
    /// Maps a height in the bridge's own 0...1 space onto the canvas.
    func y(_ v: CGFloat) -> CGFloat { (size.height - unit) * 0.88 + v * unit }

    var deck: CGFloat { y(0.66) }
    var water: CGFloat { y(0.80) }
    var towerTop: CGFloat { y(0.17) }
    var leftTower: CGFloat { size.width * 0.29 }
    var rightTower: CGFloat { size.width * 0.71 }

    /// Height of the main cable above any x: parabolic between the towers, sagging to the shore outside them.
    func cable(_ x: CGFloat) -> CGFloat {
        if x < leftTower || x > rightTower {
            let reach = leftTower
            let t = x < leftTower ? max(0, x / reach) : max(0, (size.width - x) / reach)
            return deck - (deck - towerTop) * pow(t, 1.7)
        }
        let half = (rightTower - leftTower) / 2
        let u = (x - (leftTower + half)) / half
        let low = deck - unit * 0.045
        return low - (low - towerTop) * u * u
    }

    var hangers: [CGFloat] {
        let count = max(24, Int(size.width / 15))
        return (1..<count).map { size.width * CGFloat($0) / CGFloat(count) }
    }
}

/// A suspension bridge that draws itself, carries sessions, and lights its
/// cable once they have arrived.
struct CrossingScene: View, Animatable {
    /// 0...1, how much of the bridge has been drawn.
    var draw: Double
    /// 0...1, how many cable lamps are lit, from the near shore to the far one.
    var lit: Double = 0
    var lampColor: Color = .white
    /// A preview changes nothing, so its lamps and parcels are outlines.
    var isPreview: Bool = false
    /// Parcels on the deck, or none when idle.
    var parcels: Int = 0
    var parcelColor: Color = .white

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var animatableData: AnimatablePair<Double, Double> {
        get { AnimatablePair(draw, lit) }
        set { draw = newValue.first; lit = newValue.second }
    }

    var body: some View {
        TimelineView(.animation(paused: parcels == 0 || reduceMotion)) { timeline in
            Canvas { context, size in
                let g = BridgeGeometry(size: size)
                drawBackdrop(context, g)
                drawBridge(context, g)
                drawLamps(context, g)
                if parcels > 0 {
                    let time = reduceMotion ? 0.8 : timeline.date.timeIntervalSinceReferenceDate
                    drawParcels(context, g, time: time)
                } else if lit > 0 && lit < 1 {
                    // Most runs finish in a blink; this one crosses as the lamps come on.
                    drawParcel(context, g, progress: lit)
                }
                drawShores(context, g)
            }
        }
        .accessibilityHidden(true)
    }

    private var night: Bool { colorScheme == .dark }
    /// Outlines need to stand out against a pale day sky as well as a dark one.
    private var outline: Color { night ? .white : rgb(0x123533) }

    private func rgb(_ hex: UInt32, _ alpha: Double = 1) -> Color {
        Color(
            .sRGB,
            red: Double((hex >> 16) & 0xFF) / 255,
            green: Double((hex >> 8) & 0xFF) / 255,
            blue: Double(hex & 0xFF) / 255,
            opacity: alpha
        )
    }

    private func ridge(_ g: BridgeGeometry, _ points: [(CGFloat, CGFloat)]) -> Path {
        var path = Path()
        let pts = points.map { CGPoint(x: g.size.width * $0.0, y: g.y($0.1)) }
        path.move(to: CGPoint(x: pts[0].x, y: g.water))
        path.addLine(to: pts[0])
        for i in 1..<pts.count {
            let a = pts[i - 1], b = pts[i]
            let mid = (a.x + b.x) / 2
            path.addCurve(to: b, control1: CGPoint(x: mid, y: a.y), control2: CGPoint(x: mid, y: b.y))
        }
        path.addLine(to: CGPoint(x: pts[pts.count - 1].x, y: g.water))
        path.closeSubpath()
        return path
    }

    private func drawBackdrop(_ context: GraphicsContext, _ g: BridgeGeometry) {
        let w = g.size.width, h = g.size.height
        let sky = Gradient(colors: night ? [rgb(0x0E2229), rgb(0x2B4B50)] : [rgb(0x9CC3C8), rgb(0xE9EEE6)])
        context.fill(
            Path(CGRect(x: 0, y: 0, width: w, height: g.water)),
            with: .linearGradient(sky, startPoint: .zero, endPoint: CGPoint(x: 0, y: g.water))
        )
        let r = g.unit * 0.085
        context.fill(
            Path(ellipseIn: CGRect(x: w * 0.585 - r, y: g.y(0.24) - r, width: r * 2, height: r * 2)),
            with: .color(night ? rgb(0xE7EEDF, 0.92) : rgb(0xFFFDF0, 0.95))
        )
        context.fill(
            ridge(g, [(-0.02, 0.60), (0.12, 0.50), (0.27, 0.64), (0.42, 0.70), (0.58, 0.67), (0.74, 0.55), (0.88, 0.61), (1.02, 0.52)]),
            with: .color(night ? rgb(0x24444A) : rgb(0xB4CECD))
        )
        context.fill(
            ridge(g, [(-0.02, 0.68), (0.10, 0.63), (0.24, 0.74), (0.50, 0.775), (0.70, 0.73), (0.86, 0.67), (1.02, 0.70)]),
            with: .color(night ? rgb(0x1C393E) : rgb(0x93B6B6))
        )
        // Fog lying on the water
        context.fill(
            Path(CGRect(x: 0, y: g.y(0.58), width: w, height: g.water - g.y(0.58))),
            with: .linearGradient(
                Gradient(colors: [rgb(night ? 0x6E9290 : 0xF4F6F0, 0), rgb(night ? 0x6E9290 : 0xF4F6F0, night ? 0.32 : 0.8)]),
                startPoint: CGPoint(x: 0, y: g.y(0.58)), endPoint: CGPoint(x: 0, y: g.water)
            )
        )
        context.fill(
            Path(CGRect(x: 0, y: g.water, width: w, height: h - g.water)),
            with: .linearGradient(
                Gradient(colors: night ? [rgb(0x1E3F45), rgb(0x10262B)] : [rgb(0x7FAAAD), rgb(0x4F8288)]),
                startPoint: CGPoint(x: 0, y: g.water), endPoint: CGPoint(x: 0, y: h)
            )
        )
        // Ripples, kept to the channel under the main span
        var ripples = Path()
        for (x, y, length) in [(0.36, 0.85, 0.07), (0.47, 0.88, 0.11), (0.62, 0.845, 0.05), (0.56, 0.93, 0.09), (0.34, 0.92, 0.05)] {
            ripples.move(to: CGPoint(x: w * x, y: g.y(y)))
            ripples.addLine(to: CGPoint(x: w * (x + length), y: g.y(y)))
        }
        context.stroke(ripples, with: .color(.white.opacity(night ? 0.12 : 0.35)), style: StrokeStyle(lineWidth: 1.5, lineCap: .round))
    }

    private func drawBridge(_ context: GraphicsContext, _ g: BridgeGeometry) {
        let w = g.size.width, h = g.unit
        let paint = rgb(night ? 0xDB4F30 : 0xCB3E1F)
        let shade = rgb(night ? 0x9C3018 : 0x962811)
        let reach = w * draw

        // Hangers follow the cable as it is drawn.
        var hangers = Path()
        for x in g.hangers where x < reach {
            hangers.move(to: CGPoint(x: x, y: g.cable(x)))
            hangers.addLine(to: CGPoint(x: x, y: g.deck))
        }
        context.stroke(hangers, with: .color(paint.opacity(0.55)), lineWidth: max(0.75, h * 0.004))

        // Towers rise out of the water ahead of the cable.
        for x in [g.leftTower, g.rightTower] {
            let rise = min(1, max(0, (draw - x / w * 0.55) / 0.35))
            guard rise > 0 else { continue }
            let base = g.water + h * 0.035
            let top = base - (base - g.towerTop + h * 0.02) * rise
            let unit = h * 0.034
            var body = Path()
            var side = Path()
            // Three setbacks, narrowing toward the top.
            for (from, to, width) in [(0.0, 0.42, 1.3), (0.42, 0.74, 1.05), (0.74, 1.0, 0.8)] {
                let y0 = base - (base - top) * from
                let y1 = base - (base - top) * to
                let half = unit * width / 2
                body.addRect(CGRect(x: x - half, y: y1, width: half * 2, height: y0 - y1))
                side.addRect(CGRect(x: x + half * 0.25, y: y1, width: half * 0.75, height: y0 - y1))
            }
            context.fill(body, with: .color(paint))
            context.fill(side, with: .color(shade))
            let pier = CGRect(x: x - unit * 1.25, y: base - h * 0.012, width: unit * 2.5, height: h * 0.03)
            context.fill(Path(roundedRect: pier, cornerRadius: 2), with: .color(rgb(night ? 0x35575A : 0xD5DED8)))
        }

        var cable = Path()
        cable.move(to: CGPoint(x: 0, y: g.cable(0)))
        var x: CGFloat = 0
        while x < reach {
            x = min(reach, x + 3)
            cable.addLine(to: CGPoint(x: x, y: g.cable(x)))
        }
        context.stroke(cable, with: .color(paint), style: StrokeStyle(lineWidth: max(1.5, h * 0.011), lineJoin: .round))

        let deck = CGRect(x: 0, y: g.deck, width: reach, height: h * 0.026)
        context.fill(Path(deck), with: .color(paint))
        context.fill(Path(CGRect(x: 0, y: deck.maxY, width: reach, height: h * 0.014)), with: .color(shade))
    }

    private func drawLamps(_ context: GraphicsContext, _ g: BridgeGeometry) {
        guard lit > 0 else { return }
        let r = max(1.7, g.unit * 0.0105)
        for (i, x) in g.hangers.enumerated() where i % 2 == 0 {
            // Each lamp takes a moment to come up as the front passes it.
            let level = min(1, max(0, (lit * 1.12 - x / g.size.width) / 0.12))
            guard level > 0 else { continue }
            let y = g.cable(x)
            func dot(_ radius: CGFloat) -> Path {
                Path(ellipseIn: CGRect(x: x - radius, y: y - radius, width: radius * 2, height: radius * 2))
            }
            if isPreview {
                context.fill(dot(r), with: .color(night ? rgb(0x1C393E, level) : .white.opacity(level)))
                context.stroke(dot(r), with: .color(outline.opacity(level)), lineWidth: 1.2)
            } else {
                context.fill(dot(r * 3), with: .color(rgb(night ? 0xFFF3C4 : 0xFFC83D, (night ? 0.24 : 0.38) * level)))
                context.fill(dot(r * (1 + 0.5 * (1 - level))), with: .color(rgb(night ? 0xFFF8DC : 0xFFE27A, level)))
            }
        }
    }

    private func drawParcels(_ context: GraphicsContext, _ g: BridgeGeometry, time: Double) {
        let count = min(parcels, 7)
        for i in 0..<count {
            let phase = (time / 2.6 + Double(i) / Double(max(count, 3))).truncatingRemainder(dividingBy: 1)
            // Accelerate off one shore and brake for the other.
            let eased = phase * phase * (3 - 2 * phase)
            drawParcel(context, g, progress: eased)
        }
    }

    private func drawParcel(_ context: GraphicsContext, _ g: BridgeGeometry, progress: Double) {
        let size = CGSize(width: g.unit * 0.075, height: g.unit * 0.052)
        let x = g.size.width * (0.06 + 0.88 * progress)
        let color = progress < 0.5 ? parcelColor : lampColor
        let rect = CGRect(x: x - size.width / 2, y: g.deck - size.height - 1, width: size.width, height: size.height)
        let box = Path(roundedRect: rect, cornerRadius: size.height * 0.28)
        if isPreview {
            context.fill(box, with: .color(.white.opacity(night ? 0.25 : 0.7)))
            context.stroke(box, with: .color(outline), lineWidth: 1.3)
        } else {
            context.fill(box, with: .color(.white))
            context.fill(Path(roundedRect: rect.insetBy(dx: 1.6, dy: 1.6), cornerRadius: size.height * 0.2), with: .color(color))
        }
    }

    private func drawShores(_ context: GraphicsContext, _ g: BridgeGeometry) {
        let w = g.size.width
        func shore(mirrored: Bool) -> Path {
            func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: w * (mirrored ? 1 - x : x), y: g.y(y)) }
            var path = Path()
            path.move(to: p(-0.01, 0.655))
            path.addLine(to: p(0.085, 0.655))
            path.addCurve(to: p(0.17, 0.86), control1: p(0.13, 0.66), control2: p(0.13, 0.84))
            path.addCurve(to: p(0.25, 1.01), control1: p(0.21, 0.88), control2: p(0.23, 0.95))
            path.addLine(to: CGPoint(x: p(0.27, 0).x, y: g.size.height))
            path.addLine(to: CGPoint(x: p(-0.01, 0).x, y: g.size.height))
            path.closeSubpath()
            return path
        }
        for mirrored in [false, true] {
            let near = mirrored ? w : 0
            let far = mirrored ? w * 0.78 : w * 0.22
            context.fill(shore(mirrored: mirrored), with: .linearGradient(
                Gradient(colors: night ? [rgb(0x0B1A1C), rgb(0x15302F)] : [rgb(0x1E4745), rgb(0x34645F)]),
                startPoint: CGPoint(x: near, y: 0), endPoint: CGPoint(x: far, y: 0)
            ))
        }
    }
}

/// The scene that greets you while the first index is read, and when nothing is open.
struct WelcomeView: View {
    let isLoading: Bool
    let title: String
    let message: String

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Local private var draw = 0.0

    var body: some View {
        VStack(spacing: 0) {
            CrossingScene(draw: draw, lampColor: SBTheme.link, parcels: isLoading ? 4 : 0, parcelColor: SBTheme.accent)
                .frame(maxHeight: .infinity)
            VStack(alignment: .leading, spacing: 8) {
                Text(title)
                    .font(SBFont.display)
                    .foregroundStyle(SBTheme.ink)
                Text(message)
                    .font(SBFont.body)
                    .foregroundStyle(SBTheme.inkSecondary)
                    .lineSpacing(3)
                    .frame(maxWidth: 460, alignment: .leading)
            }
            .contentTransition(.opacity)
            .frame(maxWidth: .infinity, minHeight: 130, alignment: .topLeading)
            .padding(.horizontal, 32)
            .padding(.top, 26)
            .padding(.bottom, 20)
        }
        .background(SBTheme.canvas)
        .onAppear {
            if reduceMotion {
                draw = 1
            } else {
                withAnimation(.easeInOut(duration: 1.5)) { draw = 1 }
            }
        }
    }
}
