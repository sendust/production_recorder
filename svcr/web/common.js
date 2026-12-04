"use strict";
// Shared helpers for all pages.

async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(url, opt);
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!r.ok) {
    const msg = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : text;
    throw new Error(msg || `HTTP ${r.status}`);
  }
  return data;
}

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "style") e.style.cssText = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "html") e.innerHTML = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) e.append(c.nodeType ? c : String(c));
  return e;
}

function toast(msg, err) {
  let box = document.getElementById("toast");
  if (!box) { box = el("div", { id: "toast" }); document.body.append(box); }
  const t = el("div", { class: err ? "err" : "" }, msg);
  box.append(t);
  setTimeout(() => t.remove(), err ? 7000 : 3000);
}

const fmt = {
  dur(sec) {
    if (sec === null || sec === undefined || !isFinite(sec)) return "--:--:--";
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600), m = Math.floor(sec / 60) % 60, s = sec % 60;
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  },
  longDur(sec) {
    if (sec === null || sec === undefined || !isFinite(sec)) return "-";
    const d = Math.floor(sec / 86400), h = Math.floor(sec / 3600) % 24, m = Math.floor(sec / 60) % 60;
    return d ? `${d}일 ${h}시간` : `${h}시간 ${String(m).padStart(2, "0")}분`;
  },
  bytes(b) {
    if (!b && b !== 0) return "-";
    const u = ["B", "KB", "MB", "GB", "TB", "PB"]; let i = 0;
    while (b >= 1000 && i < u.length - 1) { b /= 1000; i++; }
    return `${b.toFixed(b >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
  },
  bps(v) {
    if (!v && v !== 0) return "-";
    const u = ["bps", "Kbps", "Mbps", "Gbps"]; let i = 0;
    while (v >= 1000 && i < u.length - 1) { v /= 1000; i++; }
    return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
  },
};

// SSE with automatic reconnect. handlers: {topic: fn(data)}
function subscribe(topics, handlers, onState) {
  let es = null, closed = false;
  const open = () => {
    es = new EventSource(`/api/v1/events?topics=${topics.join(",")}`);
    es.onopen = () => onState && onState(true);
    es.onerror = () => { onState && onState(false); };
    for (const t of topics) es.addEventListener(t, ev => {
      try { handlers[t] && handlers[t](JSON.parse(ev.data)); } catch (e) { console.error(t, e); }
    });
  };
  open();
  return { close() { closed = true; es && es.close(); } };
}

function modal(title, body, buttons) {
  const bg = el("div", { class: "modal-bg" });
  const close = () => bg.remove();
  const ft = el("div", { class: "ft" });
  for (const b of buttons || [{ label: "닫기" }]) {
    ft.append(el("button", { class: b.cls || "", onclick: async () => {
      if (b.action) { const keep = await b.action(close); if (keep === true) return; }
      close();
    } }, b.label));
  }
  bg.append(el("div", { class: "modal" }, el("div", { class: "hd" }, title), el("div", { class: "bd" }, body), ft));
  bg.addEventListener("mousedown", e => { if (e.target === bg) close(); });
  document.body.append(bg);
  return { close, bg };
}

function clockTick(node) {
  const upd = () => {
    const d = new Date();
    const p = n => String(n).padStart(2, "0");
    node.textContent = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  };
  upd(); setInterval(upd, 500);
}

// clipboard copy; navigator.clipboard needs a secure context (https/localhost), so fall back
// to execCommand for plain http://<ip> pages
async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  const ta = el("textarea", { style: "position:fixed;left:-9999px;top:0" });
  ta.value = text; document.body.append(ta); ta.select();
  const ok = document.execCommand("copy"); ta.remove();
  if (!ok) throw new Error("브라우저가 복사를 허용하지 않습니다");
}

function lsGet(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } }
function lsSet(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } }

// Directory picker backed by /api/v1/fs/browse
function pickDir(start, onPick) {
  const list = el("div", { style: "display:grid;gap:2px;max-height:50vh;overflow:auto" });
  const cur = el("input", { type: "text", style: "width:100%", value: start || "/" });
  const wstat = el("div", { class: "wstat" });
  const load = async (p) => {
    try {
      wstat.className = "wstat"; wstat.textContent = "쓰기 확인 중…";
      const r = await api("GET", `/api/v1/fs/browse?path=${encodeURIComponent(p)}&check_write=true`);
      wstat.className = "wstat " + (r.writable ? "ok" : "bad");
      wstat.textContent = r.writable ? "✓ 쓰기 가능" : `✗ 쓰기 불가: ${r.write_error || "권한 없음"}`;
      cur.value = r.path; list.innerHTML = "";
      if (r.parent !== null) list.append(el("button", { class: "small", style: "text-align:left", onclick: () => load(r.parent) }, "⬆ .."));
      for (const d of r.dirs) list.append(el("button", { class: "small", style: "text-align:left",
        onclick: () => load((r.path === "/" ? "" : r.path) + "/" + d) }, "📁 " + d));
    } catch (e) { toast(e.message, true); }
  };
  cur.addEventListener("change", () => load(cur.value));
  modal("폴더 선택", el("div", { style: "display:grid;gap:8px" }, cur, wstat, list), [
    { label: "취소" }, { label: "선택", cls: "primary", action: () => onPick(cur.value) }]);
  load(start || "/");
}

// "?" help icon with a balloon (hover or click; click pins it until clicked elsewhere).
// content: string | Node | async () => string|Node (loaded each time the balloon opens)
const TIP = { node: null, anchor: null, pinned: false, hideT: null };

function tipNode() {
  if (!TIP.node) {
    TIP.node = el("div", { id: "tip", role: "tooltip" });
    TIP.node.addEventListener("mouseenter", () => clearTimeout(TIP.hideT));
    TIP.node.addEventListener("mouseleave", () => { if (!TIP.pinned) hideTip(150); });
    document.body.append(TIP.node);
    document.addEventListener("mousedown", e => {
      if (TIP.pinned && !TIP.node.contains(e.target) && e.target !== TIP.anchor) hideTip(0, true);
    });
    document.addEventListener("keydown", e => { if (e.key === "Escape") hideTip(0, true); });
    window.addEventListener("scroll", () => TIP.anchor && placeTip(), true);
  }
  return TIP.node;
}

function placeTip() {
  const t = TIP.node, r = TIP.anchor.getBoundingClientRect();
  const w = t.offsetWidth, h = t.offsetHeight, vw = innerWidth, vh = innerHeight;
  let x = Math.min(Math.max(8, r.left - 10), vw - w - 8);
  let y = r.bottom + 6;
  if (y + h > vh - 8 && r.top - h - 6 > 8) y = r.top - h - 6;
  t.style.left = `${x}px`; t.style.top = `${Math.max(8, Math.min(y, vh - h - 8))}px`;
}

async function showTip(anchor, content) {
  const t = tipNode();
  clearTimeout(TIP.hideT);
  if (TIP.anchor && TIP.anchor !== anchor) TIP.anchor.classList.remove("pinned");
  TIP.anchor = anchor;
  const put = c => { t.replaceChildren(c && c.nodeType ? c : String(c ?? "")); placeTip(); };
  t.classList.add("on");
  if (typeof content === "function") {
    put("불러오는 중…");
    try { const c = await content(); if (TIP.anchor === anchor) put(c); }
    catch (e) { if (TIP.anchor === anchor) put(`불러오지 못함: ${e.message}`); }
  } else put(content);
}

function hideTip(delay = 0, force = false) {
  clearTimeout(TIP.hideT);
  TIP.hideT = setTimeout(() => {
    if (TIP.pinned && !force) return;
    TIP.pinned = false;
    if (TIP.anchor) TIP.anchor.classList.remove("pinned");
    TIP.anchor = null;
    if (TIP.node) TIP.node.classList.remove("on");
  }, delay);
}

function helpTip(content) {
  const q = el("span", { class: "qhelp", tabindex: 0, role: "button", "aria-label": "도움말" }, "?");
  q.addEventListener("mouseenter", () => { if (!TIP.pinned) showTip(q, content); });
  q.addEventListener("mouseleave", () => { if (!TIP.pinned) hideTip(200); });
  q.addEventListener("focus", () => { if (!TIP.pinned) showTip(q, content); });
  q.addEventListener("blur", () => { if (!TIP.pinned) hideTip(200); });
  q.addEventListener("click", e => {
    e.preventDefault(); e.stopPropagation();
    if (TIP.pinned && TIP.anchor === q) return hideTip(0, true);
    TIP.pinned = true; q.classList.add("pinned"); showTip(q, content);
  });
  return q;
}

// Running backend build (git commit of the server's source tree, read at server start).
// b = /api/v1/info .build  -> "2da04fd · 2026-11-28 23:23" (+ "수정됨" when the tree had
// uncommitted changes when the server started)
function buildText(b) {
  if (!b || !b.commit) return "build ?";
  const d = new Date(b.date), p = n => String(n).padStart(2, "0");
  const when = isNaN(d) ? b.date : `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  return `${b.short} · ${when}${b.dirty ? " · 수정됨" : ""}`;
}
function buildTitle(b) {
  if (!b) return "";
  if (!b.commit) return `백엔드 버전을 알 수 없음${b.error ? ": " + b.error : ""}${b.started ? "\n서버 시작: " + b.started : ""}`;
  return `실행 중인 백엔드\ncommit ${b.commit}\n${b.subject || ""}\n커밋 시각: ${b.date}` +
    (b.dirty ? "\n※ 서버 시작 시 커밋되지 않은 변경이 있었음" : "") + `\n서버 시작: ${b.started}`;
}
function buildBadge(b, label) {
  return el("span", { class: "build mono" + (b && b.dirty ? " dirty" : ""), title: buildTitle(b) },
    label ? `${label} ` : "", buildText(b));
}
async function showBuild(nodeId) {
  const node = document.getElementById(nodeId);
  if (!node) return;
  try { const info = await api("GET", "/api/v1/info"); node.replaceChildren(buildBadge(info.build, "build")); }
  catch { node.replaceChildren(buildBadge(null, "build")); }
}

// System clock quality (chrony) - c = /api/v1/status .sys.clock or sysinfo .clock
const fmtMs = v => v === null || v === undefined ? "-" : Math.abs(v) >= 100 ? `${v.toFixed(0)} ms`
  : Math.abs(v) >= 1 ? `${v.toFixed(2)} ms` : `${(v * 1000).toFixed(0)} µs`;
function clockTitle(c) {
  if (!c) return "시계 상태 정보 없음 (이전 버전 서버?)";
  if (!c.running) return `chrony 응답 없음 — ${c.text || ""}`;
  return [`시계 품질: ${c.label}`, `clock source: ${c.source || "-"}${c.source_ip ? ` (${c.source_ip})` : ""}${c.source_stratum != null ? ` · 소스 stratum ${c.source_stratum}` : ""}`,
    `이 호스트 stratum ${c.stratum ?? "-"}`,
    `정밀도 ±${fmtMs(c.precision_ms)}  (|offset| + RMS + 소스 jitter)`,
    `offset ${fmtMs(c.offset_ms)} · RMS ${fmtMs(c.rms_ms)} · jitter ${fmtMs(c.jitter_ms)}`,
    `UTC 기준 최대 오차 (root distance) ${fmtMs(c.root_dist_ms)}`,
    c.update_age !== null && c.update_age !== undefined ? `마지막 갱신 ${Math.round(c.update_age)}초 전` : "",
    `leap: ${c.leap || "-"}`].filter(Boolean).join("\n");
}
function clockPill(c, prefix = "CLK") {
  const cls = c ? c.cls : "warn";
  const val = !c ? "?" : c.grade === "unsync" || c.grade === "unknown" || c.grade === "local" ? c.label
    : `${c.label} ±${fmtMs(c.precision_ms)}`;
  return el("span", { class: `pill clk ${cls}`, title: clockTitle(c) }, `${prefix} ${val}`);
}

// progress bar (.xfer) with the light sweep while `active`. Cards and job lists rebuild their
// DOM on every status update (about once a second while recording), which restarted the CSS
// animation each time so the sweep never got past the left end. A negative delay taken from
// the clock puts every new bar at the same phase, so the sweep runs on across rebuilds.
// = .xfer.active > i::after animation-duration (4 s with prefers-reduced-motion)
const XFER_SHINE_MS = () => matchMedia("(prefers-reduced-motion: reduce)").matches ? 4000 : 1400;
function xferBar(pct, active) {
  const bar = el("div", { class: "xfer" + (active ? " active" : "") },
    el("i", { style: `width:${Math.max(0, Math.min(100, +pct || 0))}%` }));
  if (active) bar.style.setProperty("--shine-delay", `-${Math.round(performance.now() % XFER_SHINE_MS())}ms`);
  return bar;
}

// Marquee: a one-line text that is wider than its box scrolls right-to-left now and then so
// the whole string can be read (target paths on the channel cards / gang tiles).
// marquee() returns a persistent node; set its text with mqSet(): the animation is only
// (re)computed when the text or the box width changes, so status updates don't restart it.
// Cycle: hold at the start, scroll to the end, hold, snap back (see @keyframes mq-scroll).
const MQ_RO = typeof ResizeObserver === "function" ? new ResizeObserver(es => es.forEach(e => mqFit(e.target))) : null;
function marquee(cls) {
  const box = el("div", { class: "mq " + (cls || "") }, el("span", { class: "mq-in" }));
  if (MQ_RO) MQ_RO.observe(box);
  return box;
}
function mqSet(box, text, title) {
  const inner = box.firstChild;
  if (title !== undefined) box.title = title;
  if (inner.textContent !== text) { inner.textContent = text; mqFit(box); }
  mqPhase(box);
}
// the scroll phase follows the page clock: a node that is re-inserted (gang tiles rebuild their
// content on every update, which restarts CSS animations) continues where it was
// box._t0 (optional) starts the cycle at that moment instead of on the page clock.
// The delay alone only places an animation that is created afterwards (node inserted, class
// "run" added); a running one would add it to the time it has already run, so it is rewound to
// 0 and the delay alone gives the phase.
function mqPhase(box) {
  if (!box._dur) return;
  box.style.setProperty("--mq-delay", `-${Math.round((performance.now() - (box._t0 || 0)) % box._dur)}ms`);
  const inner = box.firstChild;
  if (inner.getAnimations) for (const a of inner.getAnimations()) a.currentTime = 0;
}
function mqFit(box) {
  const inner = box.firstChild;
  const dist = inner.scrollWidth - box.clientWidth;
  if (!box.isConnected || box.clientWidth === 0 || dist <= 2) {
    box.classList.remove("run"); box._mq = 0; box._dur = 0; return;
  }
  if (box._mq === dist) return;                         // same layout: keep the running animation
  box._mq = dist;
  const scroll = Math.max(2, dist / 45);                 // ~45 px/s
  const total = scroll / 0.55 + 0.4;                     // scroll is 55 % of the cycle (20 %..75 %)
  box.style.setProperty("--mq-dist", `-${dist + 4}px`);
  box._dur = Math.round(total * 1000);
  box.style.setProperty("--mq-dur", `${box._dur}ms`);
  mqPhase(box);
  box.classList.add("run");
}

// REC / TARGET paths of a host's disk report: [{path, disk}] sorted by path. Hosts older than
// the rec_paths / target_paths fields fall back to every path of a disk that has the role.
// Used by the system panel (one REC + one TARGET tile) and the gang host path slots, which show
// the paths in turn: PSLOT_MIN_MS per path, or one marquee cycle when the path scrolls.
const PSLOT_MIN_MS = 5000;
function diskRolePaths(disks, role) {
  const out = [];
  for (const d of disks || []) {
    const list = d[`${role}_paths`] || ((d.roles || []).includes(role) ? d.paths : []);
    for (const p of list) if (!out.some(x => x.path === p)) out.push({ path: p, disk: d });
  }
  return out.sort((a, b) => a.path.localeCompare(b.path));
}

// big "which host is this page on" badge: configured server name, plus the OS hostname when it
// differs (timesync / gang pages)
async function showHostBadge(id) {
  const node = document.getElementById(id);
  if (!node) return;
  try {
    renderHostBadge(node, await api("GET", "/api/v1/info"));
    document.title = `${node.dataset.name} · ${document.title.replace(/^.* · /, "")}`;
  } catch { node.textContent = location.hostname; }
}

// big, clearly visible "which host is this" badge (main / gang / timesync pages)
function renderHostBadge(node, info) {
  const name = info.name || info.host || "?";
  const os = info.host && info.host.toLowerCase() !== String(name).toLowerCase() ? info.host : "";
  node.classList.add("hostbadge");
  node.dataset.name = name;
  node.replaceChildren(el("span", { class: "hb-ic" }, "🖥"), el("b", {}, name), os ? el("span", { class: "hb-os" }, os) : "");
  node.title = `이 페이지를 실행 중인 호스트: ${name}${os ? ` (hostname ${os})` : ""}\n${location.host}`;
}
