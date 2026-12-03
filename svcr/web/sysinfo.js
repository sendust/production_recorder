"use strict";
// Host metrics panel. Every tile has the same fixed size: a title line, a value line
// (both single-line with ellipsis) and a fixed-height canvas, so text length never
// changes the graph size. In overlay mode the time graph and the current-value bar share
// the canvas. The backend keeps 10 min of samples; the visible window is 1/5/10 min
// (default 1 min). Redraw only when a sample arrives (1 Hz), never in an animation loop.

const SYS_COLORS = { cpu: "#3d8bfd", mem: "#a970ff", gpu: "#22b45a", enc: "#f0a020", rx: "#3dc7fd", tx: "#ff7a59" };
const SYS_WINDOWS = [60, 300, 600];

class SysPanel {
  constructor(root, opts = {}) {
    this.root = root;
    this.compact = !!opts.compact;
    this.mode = lsGet("sys.mode", "overlay");
    this.windowSec = lsGet("sys.window", 60);
    this.hist = [];
    this.tiles = {};
    this.grid = el("div", { class: "sys-grid" + (this.compact ? " compact" : "") });
    root.append(this.grid);
    window.addEventListener("resize", () => this.redraw());
    setInterval(() => this.rotate(), 250);
  }

  async loadHistory() {
    try { this.hist = (await api("GET", "/api/v1/sysinfo/history")) || []; } catch { this.hist = []; }
  }

  cycleMode() {
    const order = ["overlay", "bar", "graph"];
    this.mode = order[(order.indexOf(this.mode) + 1) % order.length];
    lsSet("sys.mode", this.mode);
    this.redraw();
    return this.mode;
  }

  cycleWindow() {
    this.windowSec = SYS_WINDOWS[(SYS_WINDOWS.indexOf(this.windowSec) + 1) % SYS_WINDOWS.length];
    lsSet("sys.window", this.windowSec);
    this.redraw();
    return this.windowLabel();
  }

  windowLabel() { return this.windowSec >= 60 ? `${this.windowSec / 60}분` : `${this.windowSec}초`; }

  tile(key, kind = "graph") {
    if (!this.tiles[key]) {
      const name = el("span", { class: "nm" }), sub = el("span", { class: "sub" });
      const val = el("div", { class: "v" });
      const body = kind === "graph" ? el("canvas") : el("div", { class: "dk" });
      const node = el("div", { class: "metric" + (kind === "disk" ? " disk-tile" : "") },
        el("div", { class: "t" }, name, sub), val, body);
      this.grid.append(node);
      this.tiles[key] = { node, name, sub, val, body, kind };
    }
    const t = this.tiles[key];
    t.seen = true;
    return t;
  }

  setText(t, name, sub, val, title) {
    t.name.textContent = name; t.sub.textContent = sub || ""; t.val.textContent = val;
    t.node.title = title || `${name} ${sub || ""}\n${val}`;
  }

  update(s) {
    if (!s) return;
    this.last = s;
    this.hist.push({ t: s.t, cpu: s.cpu, mem: s.mem, gpu: s.gpus && s.gpus[0] ? s.gpus[0].util : null,
      enc: s.gpus && s.gpus[0] ? s.gpus[0].enc : null,
      net: Object.fromEntries(Object.entries(s.nics || {}).map(([n, v]) => [n, [v.rx, v.tx]])) });
    if (this.hist.length > 700) this.hist.splice(0, this.hist.length - 700);
    this.redraw();
  }

  redraw() {
    const s = this.last;
    if (!s) return;
    for (const t of Object.values(this.tiles)) t.seen = false;
    const tEnd = s.t, tStart = tEnd - this.windowSec;
    const H = this.hist.filter(h => h.t >= tStart);
    const series = (f, color) => ({ pts: H.map(h => [h.t, f(h)]), color });

    let t = this.tile("cpu");
    const cores = s.percpu || [];
    const busiest = cores.length ? Math.max(...cores) : 0;
    this.setText(t, "CPU", `${s.cores || "?"} cores · load ${s.load ? s.load.toFixed(1) : "-"}`,
      `${s.cpu.toFixed(0)}%${cores.length ? `  (최대 코어 ${busiest.toFixed(0)}%)` : ""}`);
    // per-core usage as vertical bars behind the total-CPU time line
    this.draw(t.body, [series(h => h.cpu, SYS_COLORS.cpu)], 100, tStart, tEnd, [s.cpu / 100], null,
      cores.length ? cores : null);

    t = this.tile("mem");
    this.setText(t, "RAM", `${fmt.bytes(s.mem_total)}`, `${s.mem.toFixed(0)}%  ${fmt.bytes(s.mem_used)} 사용`);
    this.draw(t.body, [series(h => h.mem, SYS_COLORS.mem)], 100, tStart, tEnd, [s.mem / 100]);

    (s.gpus || []).forEach((g, i) => {
      t = this.tile(`gpu${i}`);
      this.setText(t, `GPU${i}`, g.name || "", `${(g.util ?? 0).toFixed(0)}%  ENC ${(g.enc ?? 0).toFixed(0)}%  ${g.temp ?? "-"}°C`);
      const ser = i === 0 ? [series(h => h.gpu, SYS_COLORS.gpu), series(h => h.enc, SYS_COLORS.enc)] : [];
      this.draw(t.body, ser, 100, tStart, tEnd, [(g.util || 0) / 100, (g.enc || 0) / 100], [SYS_COLORS.gpu, SYS_COLORS.enc]);
    });

    for (const [n, v] of Object.entries(s.nics || {})) {
      t = this.tile(`nic:${n}`);
      const ip = (v.ipv4 || []).join(", ") || "IP 없음";
      this.setText(t, `NIC ${n}`, ip, `↓${fmt.bps(v.rx)}  ↑${fmt.bps(v.tx)}${v.speed ? "  / " + fmt.bps(v.speed) : ""}`);
      const rx = series(h => h.net && h.net[n] ? h.net[n][0] : null, SYS_COLORS.rx);
      const tx = series(h => h.net && h.net[n] ? h.net[n][1] : null, SYS_COLORS.tx);
      const peak = Math.max(1e6, ...rx.pts.concat(tx.pts).map(p => p[1] || 0));
      const scale = v.speed || peak * 1.2;
      this.draw(t.body, [rx, tx], scale, tStart, tEnd, [v.rx / scale, v.tx / scale], [SYS_COLORS.rx, SYS_COLORS.tx]);
    }

    // system clock quality (chrony): grade + precision, click opens the time sync page
    if (s.clock) {
      const c = s.clock;
      t = this.tile("clock", "disk");
      const exact = !["unsync", "unknown", "local"].includes(c.grade);
      this.setText(t, "CLOCK", c.source || "", `${c.label}${exact ? `  ±${fmtMs(c.precision_ms)}` : ""}`, clockTitle(c) + "\n\n클릭: 시간 동기 (chrony) 설정");
      t.val.className = `v clk-${c.cls}`;
      if (!t.node.dataset.link) {
        t.node.dataset.link = "1"; t.node.style.cursor = "pointer";
        t.node.addEventListener("click", () => window.open("/timesync", "svcr_settings"));
      }
      // precision on a log scale: 0.1 ms (empty) .. 30 ms (full)
      const frac = exact ? Math.max(0.02, Math.min(1, Math.log10(Math.max(c.precision_ms, 0.1) / 0.1) / Math.log10(300))) : 1;
      t.body.replaceChildren(el("div", { class: "bar" }, el("i", { class: c.cls === "ok" ? "" : c.cls === "warn" ? "hi" : "full", style: `width:${(frac * 100).toFixed(1)}%` })),
        el("div", {}, c.running ? `offset ${fmtMs(c.offset_ms)} · RMS ${fmtMs(c.rms_ms)} · 이 호스트 stratum ${c.stratum ?? "-"}` : (c.text || "")),
        el("div", { class: "muted" }, c.running ? `UTC 최대 오차 ${fmtMs(c.root_dist_ms)}${c.update_age != null ? ` · ${Math.round(c.update_age)}초 전 갱신` : ""}` : ""));
    }

    // one REC and one TARGET tile; several paths of a role are shown in turn (see rotate())
    for (const role of ["rec", "target"]) {
      const items = diskRolePaths(s.disks, role);
      if (!items.length) continue;
      t = this.tile(`disk:${role}`, "disk");
      if (!t.mq) {
        t.mq = marquee("dpath"); t.cnt = el("span", { class: "dcnt mono" });
        t.name.replaceChildren(el("span", { class: `role ${role}` }, role === "rec" ? "REC" : "TARGET"), t.cnt);
        t.sub.replaceChildren(t.mq);
        t.idx = 0; t.t0 = performance.now();
      }
      const cur = t.items && t.items[t.idx] && t.items[t.idx].path;
      t.items = items;
      const i = items.findIndex(x => x.path === cur);
      this.diskTile(t, role, i < 0 ? 0 : i, i < 0);
    }

    for (const [k, tl] of Object.entries(this.tiles)) if (!tl.seen) { tl.node.remove(); delete this.tiles[k]; }
  }

  // disk tile for item idx of t.items; restart = a new path is shown (marquee from the start)
  diskTile(t, role, idx, restart) {
    t.idx = idx;
    const { path, disk: d } = t.items[idx];
    if (restart) {
      t.t0 = performance.now(); t.mq._t0 = t.t0;
      t.node.classList.remove("swap"); void t.node.offsetWidth; t.node.classList.add("swap");
    }
    t.cnt.textContent = t.items.length > 1 ? `${idx + 1}/${t.items.length}` : "";
    const label = role === "rec" ? "REC" : "TARGET";
    const others = t.items.map((x, j) => `${j === idx ? "▶ " : "   "}${x.path}`).join("\n");
    mqSet(t.mq, path, "");
    const pct = d.total ? (1 - d.free / d.total) * 100 : 0;
    t.val.textContent = d.ok ? `여유 ${fmt.bytes(d.free)} / ${fmt.bytes(d.total)}` : `오류: ${d.error}`;
    t.node.title = `${label} 경로 (${t.items.length}개)\n${others}${d.stale ? "\n(응답 지연)" : ""}`;
    const nCh = new Set((d.recording || []).map(r => r.name)).size;
    const est = d.est_sec !== null && d.est_sec !== undefined
      ? `녹화 가능 ${fmt.longDur(d.est_sec)} · ${nCh}ch ${(d.rate_mbps || 0).toFixed(0)} Mbps`
      : `전체 ${d.channels_all}ch 녹화 시 ${d.est_all_sec ? fmt.longDur(d.est_all_sec) : "-"}`;
    const cls = pct > 95 ? "full" : pct > 85 ? "hi" : "";
    t.body.replaceChildren(el("div", { class: "bar" }, el("i", { class: cls, style: `width:${pct.toFixed(1)}%` })),
      el("div", { class: "est" + (d.est_sec ? " on" : "") }, est),
      el("div", { class: "muted" }, `${(100 - pct).toFixed(1)}% 남음${d.stale ? " · 응답 지연" : ""}`));
  }

  // next path once the current one has been shown for PSLOT_MIN_MS / one marquee cycle
  rotate() {
    const now = performance.now();
    for (const role of ["rec", "target"]) {
      const t = this.tiles[`disk:${role}`];
      if (!t || !t.items || t.items.length < 2) continue;
      if (now - t.t0 >= Math.max(PSLOT_MIN_MS, t.mq._dur || 0))
        this.diskTile(t, role, (t.idx + 1) % t.items.length, true);
    }
  }

  // series: [{pts: [[t, v]], color}], values in [0, max]; bars: fractions 0..1
  draw(cv, series, max, tStart, tEnd, bars, barColors, cores) {
    const dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, h = cv.clientHeight;
    if (!w || !h) return;
    if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
      cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
    }
    const c = cv.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, w, h);
    c.fillStyle = "#0b0e12"; c.fillRect(0, 0, w, h);
    const showBar = this.mode !== "graph", showGraph = this.mode !== "bar" && !this.compact;
    if (showBar && cores) {
      // one thin vertical bar per core; colour turns amber/red for hot cores
      const n = cores.length, bw = w / n, gap = bw > 4 ? 1 : 0;
      cores.forEach((v, i) => {
        const frac = Math.max(0, Math.min(1, v / 100));
        const col = v >= 90 ? "#e5343b" : v >= 70 ? "#f0a020" : SYS_COLORS.cpu;
        c.fillStyle = col + (showGraph ? "66" : "cc");
        c.fillRect(i * bw, h - frac * h, Math.max(1, bw - gap), frac * h);
      });
    } else if (showBar) {
      const colors = barColors || series.map(s => s.color);
      const bh = h / bars.length;
      bars.forEach((b, i) => {
        const frac = Math.max(0, Math.min(1, b || 0));
        c.fillStyle = colors[i % colors.length] + (showGraph ? "40" : "cc");
        c.fillRect(0, i * bh + (showGraph ? 0 : 1), w * frac, bh - (showGraph ? 0 : 2));
      });
    }
    if (!this.compact) {
      c.fillStyle = "#ffffff1c";
      for (const g of [0.25, 0.5, 0.75]) c.fillRect(0, Math.round(h * g), w, 1);
    }
    if (showGraph) {
      const span = Math.max(1, tEnd - tStart);
      for (const s of series) {
        c.beginPath();
        let started = false, prevT = null;
        for (const [t, v] of s.pts) {
          if (v === null || v === undefined) { started = false; continue; }
          if (prevT !== null && t - prevT > 5) started = false;   // gap in data
          const x = ((t - tStart) / span) * w, y = h - Math.min(1, v / max) * (h - 2) - 1;
          if (!started) { c.moveTo(x, y); started = true; } else c.lineTo(x, y);
          prevT = t;
        }
        c.strokeStyle = s.color; c.lineWidth = 1.4; c.stroke();
      }
      c.fillStyle = "#b8c0cc"; c.font = "9px monospace"; c.textAlign = "left";
      c.fillText(`-${this.windowLabel()}`, 3, h - 3);
    }
  }
}
