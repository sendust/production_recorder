"use strict";
// Live view for the gang page: WebRTC preview (WHEP from the channel's own host MediaMTX)
// and 8 horizontal audio level meters under a channel tile.
//
//   +-----------------------+
//   |        video          |
//   +-----------------------+
//   1 ━━━━━━━━   5 ━━━━━━━━
//   2 ━━━━━━━━   6 ━━━━━━━━
//   3 ━━━━━━━━   7 ━━━━━━━━
//   4 ━━━━━━━━   8 ━━━━━━━━
//
// Levels: RMS of each channel in dBFS on a log (dB-linear) scale -60..0, green < -18 <
// yellow < -6 < red, with a peak hold tick (same ballistics as the main page meters).
// Needs reader.js (MediaMTXWebRTCReader). One LiveView per tile; the gang page keeps them
// across re-renders and re-appends the same node, so the WebRTC sessions survive updates.

const LIVE = { views: new Map(), ctx: null, raf: 0 };
const LV_MIN_DB = -60, LV_MAX_DB = 0;
const lvFrac = db => Math.max(0, Math.min(1, (db - LV_MIN_DB) / (LV_MAX_DB - LV_MIN_DB)));

function liveAudioCtx() {
  if (!LIVE.ctx) LIVE.ctx = new (window.AudioContext || window.webkitAudioContext)();
  return LIVE.ctx;
}
// browsers start an AudioContext suspended until the first user gesture
document.addEventListener("click", () => { if (LIVE.ctx && LIVE.ctx.state === "suspended") LIVE.ctx.resume(); });

class LiveView {
  constructor() {
    this.readers = [];
    this.analysers = new Array(8).fill(null);
    this.levels = new Array(8).fill(0);
    this.peaks = new Array(8).fill(0);
    this.peakUntil = new Array(8).fill(0);
    this.lastTs = 0;
    this.key = null;            // "<whep base>|<ffmpeg pid>": reconnect when the stream changes
    this.video = el("video", { muted: true, autoplay: true, playsinline: true });
    this.video.muted = true;
    this.ovl = el("div", { class: "lv-ovl" }, "프리뷰 없음");
    this.canvas = el("canvas", { class: "lv-meters" });
    this.node = el("div", { class: "lv", onclick: e => e.stopPropagation() },
      el("div", { class: "lv-vid" }, this.video, this.ovl),
      el("div", { class: "lv-mwrap" }, this.canvas));
  }

  // base: "http://host:8889", paths: {v, a12, a34, a56, a78}; live=false closes the stream
  set(base, paths, pid, live, note) {
    const key = live && base && paths ? `${base}|${pid}` : null;
    this.ovl.textContent = key ? "" : (note || "프리뷰 없음");
    if (key === this.key) return;
    this.key = key;
    this.close();
    if (!key) return;
    this.readers.push(new MediaMTXWebRTCReader({
      url: `${base}/${paths.v}/whep`, onError: () => {},
      onTrack: ev => {
        if (ev.track.kind !== "video") return;
        this.video.srcObject = ev.streams[0];
        this.video.play().catch(() => {});    // autoplay alone does not start it reliably here
      },
    }));
    ["a12", "a34", "a56", "a78"].forEach((k, pair) => this.readers.push(new MediaMTXWebRTCReader({
      url: `${base}/${paths[k]}/whep`, onError: () => {},
      onTrack: ev => { if (ev.track.kind === "audio") this.attachAudio(ev.streams[0], pair); },
    })));
  }

  attachAudio(stream, pair) {
    const ctx = liveAudioCtx();
    // Chrome only feeds WebAudio from a remote stream that is also attached to a media element
    const sink = new Audio(); sink.muted = true; sink.srcObject = stream; sink.play().catch(() => {});
    const src = ctx.createMediaStreamSource(stream);
    const split = ctx.createChannelSplitter(2);
    src.connect(split);
    for (let i = 0; i < 2; i++) {
      const an = ctx.createAnalyser();
      an.fftSize = 1024;
      split.connect(an, i);
      this.analysers[pair * 2 + i] = { an, buf: new Float32Array(an.fftSize), src, sink };
    }
  }

  close() {
    for (const r of this.readers) { try { r.close(); } catch { /* ignore */ } }
    this.readers = [];
    for (const a of this.analysers) if (a) { try { a.src.disconnect(); a.sink.srcObject = null; } catch { /* ignore */ } }
    this.analysers = new Array(8).fill(null);
    this.levels.fill(0); this.peaks.fill(0);
    this.video.srcObject = null;
  }

  draw(ts) {
    const cv = this.canvas, dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, h = cv.clientHeight;
    if (!w || !h) return;
    if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
      cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
    }
    const dt = this.lastTs ? (ts - this.lastTs) / 1000 : 0;
    this.lastTs = ts;
    const c = cv.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, w, h);
    const y18 = lvFrac(-18), y6 = lvFrac(-6);
    const rowH = h / 4, barH = Math.max(3, Math.min(5, rowH - 5));   // thin bars
    const colW = w / 2, labelW = 11, gap = 8;
    c.font = "9px monospace"; c.textBaseline = "middle"; c.textAlign = "left";
    for (let i = 0; i < 8; i++) {
      const a = this.analysers[i];
      let target = 0;
      if (a) {
        a.an.getFloatTimeDomainData(a.buf);
        let sum = 0;
        for (let j = 0; j < a.buf.length; j++) sum += a.buf[j] * a.buf[j];
        const rms = Math.sqrt(sum / a.buf.length);
        target = lvFrac(rms > 0 ? 20 * Math.log10(rms) : LV_MIN_DB);
      }
      this.levels[i] += (target - this.levels[i]) * (target > this.levels[i] ? 0.6 : 0.12);   // fast attack, slow release
      if (target >= this.peaks[i]) { this.peaks[i] = target; this.peakUntil[i] = ts + 1200; }
      else if (ts > this.peakUntil[i]) this.peaks[i] = Math.max(target, this.peaks[i] - 0.45 * dt);
      const col = i < 4 ? 0 : 1, row = i % 4;
      const x0 = col * colW + labelW, bw = colW - labelW - (col ? 2 : gap), cy = row * rowH + rowH / 2;
      const y = cy - barH / 2;
      c.fillStyle = "#8b94a3"; c.fillText(String(i + 1), col * colW + 1, cy + 0.5);
      c.fillStyle = "#151a21"; c.fillRect(x0, y, bw, barH);
      const lv = this.levels[i];
      const seg = (from, to, color) => {
        const a0 = Math.min(lv, from), a1 = Math.min(lv, to);
        if (a1 > a0) { c.fillStyle = color; c.fillRect(x0 + bw * a0, y, bw * (a1 - a0), barH); }
      };
      seg(0, y18, "#22b45a"); seg(y18, y6, "#e6c229"); seg(y6, 1, "#e5343b");
      if (this.peaks[i] > 0.01) {
        c.fillStyle = this.peaks[i] > y6 ? "#ff5b61" : "#e6e9ee";
        c.fillRect(x0 + bw * this.peaks[i] - 1, y - 1, 2, barH + 2);
      }
    }
  }
}

// keep / create the LiveView of a tile key; views not touched since the last sweep are closed
function liveView(key) {
  let v = LIVE.views.get(key);
  if (!v) { v = new LiveView(); LIVE.views.set(key, v); }
  v.seen = true;
  return v;
}
function liveSweep() {
  for (const [k, v] of LIVE.views) {
    if (!v.seen) { v.close(); LIVE.views.delete(k); } else v.seen = false;
  }
}
function liveCloseAll() {
  for (const v of LIVE.views.values()) v.close();
  LIVE.views.clear();
}
function liveLoop(ts) {
  for (const v of LIVE.views.values()) v.draw(ts);
  LIVE.raf = requestAnimationFrame(liveLoop);
}
