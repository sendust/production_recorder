"use strict";
// Host metrics panel: each metric tile draws its time-series graph and a bar for the
// current value on the same canvas (overlay mode) to save space.
// Modes: overlay | bar | graph (stored per browser). Redraw happens only when a sample
// arrives (1 Hz), never in an animation loop.

const SYS_COLORS = { cpu: "#3d8bfd", mem: "#a970ff", gpu: "#22b45a", enc: "#f0a020", rx: "#3dc7fd", tx: "#ff7a59" };

class SysPanel {
  constructor(root, opts = {}) {
    this.root = root;
    this.compact = !!opts.compact;
    this.mode = lsGet("sys.mode", "overlay");
    this.hist = [];
    this.maxPts = 600;
    this.tiles = {};
    this.grid = el("div", { class: "sys-grid" + (this.compact ? " compact" : "") });
    this.disks = el("div", { class: "disks" });
    root.append(this.grid, this.disks);
    window.addEventListener("resize", () => this.redraw());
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

  tile(key, title) {
    if (!this.tiles[key]) {
      const val = el("b", {}, "-");
      const cv = el("canvas");
      const node = el("div", { class: "metric" }, el("div", { class: "t" }, el("span", {}, title), val), cv);
      this.grid.append(node);
      this.tiles[key] = { node, val, cv, seen: true };
    }
    this.tiles[key].seen = true;
    return this.tiles[key];
  }

  update(s) {
    if (!s) return;
    this.last = s;
    this.hist.push({ t: s.t, cpu: s.cpu, mem: s.mem, gpu: s.gpus && s.gpus[0] ? s.gpus[0].util : null,
      enc: s.gpus && s.gpus[0] ? s.gpus[0].enc : null,
      net: Object.fromEntries(Object.entries(s.nics || {}).map(([n, v]) => [n, [v.rx, v.tx]])) });
    if (this.hist.length > this.maxPts) this.hist.splice(0, this.hist.length - this.maxPts);
    this.redraw();
    this.renderDisks(s.disks || []);
  }

  redraw() {
    const s = this.last;
    if (!s) return;
    for (const t of Object.values(this.tiles)) t.seen = false;
    const H = this.hist;
    let t = this.tile("cpu", `CPU (${s.cores || "?"} cores, load ${s.load ? s.load.toFixed(1) : "-"})`);
    t.val.textContent = `${s.cpu.toFixed(0)}%`;
    this.draw(t.cv, [{ data: H.map(h => h.cpu), color: SYS_COLORS.cpu }], 100, s.cpu / 100);

    t = this.tile("mem", "RAM");
    t.val.textContent = `${s.mem.toFixed(0)}%  ${fmt.bytes(s.mem_used)} / ${fmt.bytes(s.mem_total)}`;
    this.draw(t.cv, [{ data: H.map(h => h.mem), color: SYS_COLORS.mem }], 100, s.mem / 100);

    (s.gpus || []).forEach((g, i) => {
      t = this.tile(`gpu${i}`, `GPU${i} ${g.name || ""}`);
      t.val.textContent = `${(g.util ?? 0).toFixed(0)}%  ENC ${(g.enc ?? 0).toFixed(0)}%  ${g.temp ?? "-"}°C`;
      const series = i === 0 ? [{ data: H.map(h => h.gpu), color: SYS_COLORS.gpu },
        { data: H.map(h => h.enc), color: SYS_COLORS.enc }] : [];
      this.draw(t.cv, series, 100, (g.util || 0) / 100, (g.enc || 0) / 100);
    });

    for (const [n, v] of Object.entries(s.nics || {})) {
      t = this.tile(`nic:${n}`, `NIC ${n}${v.speed ? " (" + fmt.bps(v.speed) + ")" : ""}`);
      t.val.textContent = `↓${fmt.bps(v.rx)} ↑${fmt.bps(v.tx)}`;
      const rx = H.map(h => h.net && h.net[n] ? h.net[n][0] : null);
      const tx = H.map(h => h.net && h.net[n] ? h.net[n][1] : null);
      const peak = Math.max(1e6, ...rx.filter(x => x !== null), ...tx.filter(x => x !== null));
      const scale = v.speed || peak * 1.2;
      this.draw(t.cv, [{ data: rx, color: SYS_COLORS.rx }, { data: tx, color: SYS_COLORS.tx }], scale,
        v.rx / scale, v.tx / scale);
    }
    for (const [k, tl] of Object.entries(this.tiles)) if (!tl.seen) { tl.node.remove(); delete this.tiles[k]; }
  }

  // series values are in [0, max]; bars are fractions 0..1
  draw(cv, series, max, ...bars) {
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
    if (showBar) {
      const colors = series.length ? series.map(s => s.color) : [SYS_COLORS.gpu, SYS_COLORS.enc];
      const bh = h / bars.length;
      bars.forEach((b, i) => {
        const frac = Math.max(0, Math.min(1, b || 0));
        c.fillStyle = colors[i % colors.length] + (showGraph ? "40" : "cc");
        c.fillRect(0, i * bh + (showGraph ? 0 : 1), w * frac, bh - (showGraph ? 0 : 2));
      });
    }
    if (showGraph) {
      for (const s of series) {
        const n = this.maxPts, d = s.data, off = n - d.length;
        c.beginPath();
        let started = false;
        d.forEach((v, i) => {
          if (v === null || v === undefined) return;
          const x = ((off + i) / (n - 1)) * w, y = h - Math.min(1, v / max) * (h - 2) - 1;
          if (!started) { c.moveTo(x, y); started = true; } else c.lineTo(x, y);
        });
        c.strokeStyle = s.color; c.lineWidth = 1.4; c.stroke();
      }
    }
    if (!this.compact) {
      c.fillStyle = "#ffffff22";
      for (const g of [0.25, 0.5, 0.75]) c.fillRect(0, Math.round(h * g), w, 1);
    }
  }

  renderDisks(disks) {
    this.disks.innerHTML = "";
    for (const d of disks) {
      const pct = d.total ? (1 - d.free / d.total) * 100 : 0;
      const cls = pct > 95 ? "full" : pct > 85 ? "hi" : "";
      const roles = d.roles.map(r => r === "rec" ? "REC" : "TARGET").join("+");
      const nCh = new Set(d.recording.map(r => r.name)).size;
      const recs = d.recording.length
        ? `녹화중 ${nCh}ch · ${[...new Set(d.recording.map(r => r.codec))].join(", ")} · 쓰기 ${d.rate_mbps.toFixed(0)} Mbps${d.recording.length > nCh ? " (녹화+전송)" : ""}`
        : "녹화 없음";
      const est = d.est_sec !== null && d.est_sec !== undefined
        ? el("span", {}, "남은 녹화 가능 ", el("b", {}, fmt.longDur(d.est_sec)))
        : el("span", { class: "muted" }, `전체 ${d.channels_all}ch 녹화 시 `,
            el("b", {}, d.est_all_sec ? fmt.longDur(d.est_all_sec) : "-"));
      this.disks.append(el("div", { class: "disk" },
        el("div", {}, el("div", { class: "mono" }, d.paths.join(", ")),
          el("div", { class: "muted" }, roles, d.ok ? "" : ` · 오류: ${d.error}`, d.stale ? " · (응답 지연)" : "")),
        el("div", {}, el("div", { class: "bar" }, el("i", { class: cls, style: `width:${pct.toFixed(1)}%` })),
          el("div", { class: "muted" }, `여유 ${fmt.bytes(d.free)} / ${fmt.bytes(d.total)} (${(100 - pct).toFixed(1)}%)`)),
        el("div", { class: "est" }, est, el("div", { class: "muted" }, recs))));
    }
  }
}
