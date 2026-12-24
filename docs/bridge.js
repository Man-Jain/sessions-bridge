// The bridge from the app, drawn on a canvas. Same geometry and colours as macos/Sources/CrossingScene.swift.
(function () {
  const canvas = document.getElementById("bridge");
  const shore = document.getElementById("far-shore");
  const ctx = canvas.getContext("2d");
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches || new URLSearchParams(location.search).has("still");
  const dark = matchMedia("(prefers-color-scheme: dark)");
  const agents = [
    { id: "codex", day: "#1C7F58", night: "#52C795" },
    { id: "antigravity", day: "#6F4DBB", night: "#B39AF2" },
    { id: "t3", day: "#2467B5", night: "#78AEF2" },
    { id: "cursor", day: "#856308", night: "#DFBA52" },
    { id: "opencode", day: "#51616F", night: "#AAB9C6" },
  ];
  const claude = { day: "#9C5A36", night: "#DDA07A" };
  let W = 0, H = 0, unit = 0, start = performance.now(), arrived = -1;

  const clamp = (x) => Math.min(1, Math.max(0, x));
  const smooth = (x) => { x = clamp(x); return x * x * (3 - 2 * x); };
  const pick = (night, day) => (dark.matches ? night : day);
  const y = (v) => (H - unit) + v * unit;
  const lt = () => W * 0.29, rt = () => W * 0.71;
  const deck = () => y(0.66), water = () => y(0.8), top = () => y(0.17);

  function cable(x) {
    if (x < lt() || x > rt()) {
      const t = Math.max(0, (x < lt() ? x : W - x) / lt());
      return deck() - (deck() - top()) * Math.pow(t, 1.7);
    }
    const half = (rt() - lt()) / 2, u = (x - lt() - half) / half, low = deck() - unit * 0.045;
    return low - (low - top()) * u * u;
  }
  function fill(style, build) { ctx.fillStyle = style; ctx.beginPath(); build(); ctx.fill(); }
  function vertical(a, b, from, to) { const g = ctx.createLinearGradient(0, from, 0, to); g.addColorStop(0, a); g.addColorStop(1, b); return g; }
  function ridge(points, style) {
    fill(style, () => {
      const p = points.map(([a, b]) => [W * a, y(b)]);
      ctx.moveTo(p[0][0], water()); ctx.lineTo(...p[0]);
      for (let i = 1; i < p.length; i++) { const m = (p[i - 1][0] + p[i][0]) / 2; ctx.bezierCurveTo(m, p[i - 1][1], m, p[i][1], ...p[i]); }
      ctx.lineTo(p[p.length - 1][0], water());
    });
  }
  function backdrop() {
    ctx.fillStyle = vertical(pick("#0E2229", "#9CC3C8"), pick("#2B4B50", "#E9EEE6"), 0, water()); ctx.fillRect(0, 0, W, water());
    const r = unit * 0.085;
    fill(pick("rgba(231,238,223,.92)", "rgba(255,253,240,.95)"), () => ctx.arc(W * 0.6, y(0.27), r, 0, 7));
    ridge([[-0.02, 0.6], [0.12, 0.5], [0.27, 0.64], [0.42, 0.7], [0.58, 0.67], [0.74, 0.55], [0.88, 0.61], [1.02, 0.52]], pick("#24444A", "#B4CECD"));
    ridge([[-0.02, 0.68], [0.1, 0.63], [0.24, 0.74], [0.5, 0.775], [0.7, 0.73], [0.86, 0.67], [1.02, 0.7]], pick("#1C393E", "#93B6B6"));
    ctx.fillStyle = vertical(pick("rgba(110,146,144,0)", "rgba(244,246,240,0)"), pick("rgba(110,146,144,.32)", "rgba(244,246,240,.8)"), y(0.58), water());
    ctx.fillRect(0, y(0.58), W, water() - y(0.58));
    ctx.fillStyle = vertical(pick("#1E3F45", "#7FAAAD"), pick("#10262B", "#4F8288"), water(), H); ctx.fillRect(0, water(), W, H - water());
    ctx.strokeStyle = pick("rgba(255,255,255,.12)", "rgba(255,255,255,.35)"); ctx.lineWidth = 1.5; ctx.lineCap = "round"; ctx.beginPath();
    for (const [a, b, l] of [[0.36, 0.85, 0.07], [0.47, 0.88, 0.11], [0.62, 0.845, 0.05], [0.56, 0.93, 0.09], [0.34, 0.92, 0.05]]) { ctx.moveTo(W * a, y(b)); ctx.lineTo(W * (a + l), y(b)); }
    ctx.stroke();
  }
  const hangers = () => { const n = Math.max(24, Math.min(96, Math.round(W / 15))); return Array.from({ length: n - 1 }, (_, i) => (W * (i + 1)) / n); };
  function bridge(draw) {
    const paint = pick("#DB4F30", "#CB3E1F"), shade = pick("#9C3018", "#962811"), reach = W * draw;
    ctx.globalAlpha = 0.55; ctx.strokeStyle = paint; ctx.lineWidth = Math.max(0.75, unit * 0.004); ctx.beginPath();
    for (const x of hangers()) if (x < reach) { ctx.moveTo(x, cable(x)); ctx.lineTo(x, deck()); }
    ctx.stroke(); ctx.globalAlpha = 1;
    for (const x of [lt(), rt()]) {
      const rise = clamp((draw - (x / W) * 0.55) / 0.35); if (!rise) continue;
      const base = water() + unit * 0.035, tip = base - (base - top() + unit * 0.02) * rise, u = unit * 0.034;
      for (const [a, b, w] of [[0, 0.42, 1.3], [0.42, 0.74, 1.05], [0.74, 1, 0.8]]) {
        const y0 = base - (base - tip) * a, y1 = base - (base - tip) * b, half = (u * w) / 2;
        ctx.fillStyle = paint; ctx.fillRect(x - half, y1, half * 2, y0 - y1 + 0.5);
        ctx.fillStyle = shade; ctx.fillRect(x + half * 0.25, y1, half * 0.75, y0 - y1 + 0.5);
      }
      fill(pick("#35575A", "#D5DED8"), () => ctx.roundRect(x - u * 1.25, base - unit * 0.012, u * 2.5, unit * 0.03, 2));
    }
    ctx.strokeStyle = paint; ctx.lineWidth = Math.max(1.5, unit * 0.011); ctx.lineJoin = "round"; ctx.beginPath(); ctx.moveTo(0, cable(0));
    for (let x = 0; x < reach;) { x = Math.min(reach, x + 3); ctx.lineTo(x, cable(x)); }
    ctx.stroke();
    ctx.fillStyle = paint; ctx.fillRect(0, deck(), reach, unit * 0.026);
    ctx.fillStyle = shade; ctx.fillRect(0, deck() + unit * 0.026, reach, unit * 0.014);
  }
  function lamps(lit) {
    const r = Math.max(1.7, unit * 0.0105);
    const all = hangers(), every = Math.max(2, Math.round(all.length / 24));
    all.forEach((x, i) => {
      if (i % every) return;
      const level = clamp((lit * 1.12 - x / W) / 0.12); if (!level) return;
      ctx.globalAlpha = level * pick(0.24, 0.38); fill(pick("#FFF3C4", "#FFC83D"), () => ctx.arc(x, cable(x), r * 3, 0, 7));
      ctx.globalAlpha = level; fill(pick("#FFF8DC", "#FFE27A"), () => ctx.arc(x, cable(x), r, 0, 7));
    });
    ctx.globalAlpha = 1;
  }
  function parcel(p, agent) {
    const w = unit * 0.075, h = unit * 0.052, x = W * (0.06 + 0.88 * p) - w / 2, t = deck() - h - 1, c = p < 0.5 ? claude : agent;
    fill("#fff", () => ctx.roundRect(x, t, w, h, h * 0.28));
    fill(pick(c.night, c.day), () => ctx.roundRect(x + 1.6, t + 1.6, w - 3.2, h - 3.2, h * 0.2));
  }
  function shores() {
    for (const m of [false, true]) {
      const X = (v) => W * (m ? 1 - v : v), g = ctx.createLinearGradient(m ? W : 0, 0, m ? W * 0.78 : W * 0.22, 0);
      g.addColorStop(0, pick("#0B1A1C", "#1E4745")); g.addColorStop(1, pick("#15302F", "#34645F"));
      fill(g, () => {
        ctx.moveTo(X(-0.01), y(0.655)); ctx.lineTo(X(0.085), y(0.655));
        ctx.bezierCurveTo(X(0.13), y(0.66), X(0.13), y(0.84), X(0.17), y(0.86));
        ctx.bezierCurveTo(X(0.21), y(0.88), X(0.23), y(0.95), X(0.25), y(1.01));
        ctx.lineTo(X(0.27), H); ctx.lineTo(X(-0.01), H);
      });
    }
  }
  function arrive(i) {
    if (i === arrived) return; arrived = i;
    [...shore.children].forEach((el, n) => el.classList.toggle("landed", n <= i));
  }
  const DRAW = 1600, TRIP = 2600, HOLD = 2600;
  function frame(now) {
    const t = still ? DRAW + TRIP * agents.length : now - start - DRAW, trips = TRIP * agents.length, loop = still ? trips : t < 0 ? -1 : t % (trips + HOLD);
    ctx.clearRect(0, 0, W, H);
    backdrop(); bridge(still ? 1 : smooth((now - start) / DRAW));
    if (loop >= 0) {
      const n = Math.min(agents.length, Math.floor(loop / TRIP)), p = (loop % TRIP) / TRIP;
      // Each arrival lights another fifth of the cable; the whole string dims before the next round.
      const lit = n < agents.length ? (n + smooth(p)) / agents.length : 1, out = loop > trips + HOLD - 500 ? 1 - (loop - trips - HOLD + 500) / 500 : 1;
      ctx.save(); lamps(lit * out); ctx.restore();
      if (n < agents.length) parcel(smooth(p), agents[n]);
      arrive(n < agents.length ? (p > 0.94 ? n : n - 1) : out > 0.5 ? agents.length - 1 : -1);
    }
    shores();
  }
  let visible = true, raf = 0;
  const tick = (now) => { frame(now); raf = !still && visible ? requestAnimationFrame(tick) : 0; };
  function resize() {
    const box = canvas.getBoundingClientRect(), d = Math.min(2, devicePixelRatio || 1);
    W = box.width; H = box.height; unit = Math.min(H * 0.62, Math.max(W * 0.36, 230));
    canvas.width = W * d; canvas.height = H * d; ctx.setTransform(d, 0, 0, d, 0, 0);
    canvas.parentElement.style.setProperty("--deck", `${H - deck()}px`);
    frame(performance.now());
  }
  new IntersectionObserver(([e]) => { visible = e.isIntersecting; if (visible && !raf) raf = requestAnimationFrame(tick); }).observe(canvas);
  dark.addEventListener("change", () => frame(performance.now()));
  addEventListener("resize", resize); resize();
})();
