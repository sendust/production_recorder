"use strict";
// Gang controller: registered channels of several SVCR hosts, batch control.

// The selection ("hostId|channelId") is shared: it lives on this server (gang_sel.json), every
// Gang page and OSC / Companion client sees the same one, and it is cleared after
// gang.sel_timeout_min minutes without a change. Clicks change it per key (add / remove), so two
// operators clicking at the same time do not overwrite each other.
const SEL = new Set();
let SELINFO = { keys: [], seq: -1 };
const CID = Math.random().toString(36).slice(2, 10);   // this tab: tells our own changes from others'
// a gang server without /api/v1/gang/selection (older backend still running after the web files
// were updated): keep the selection in this browser as before
let SEL_LOCAL = false;
let HOSTS = [], GCFG = { hosts: [] };
let LIVE_ON = lsGet("gang.live", false);    // live view: preview video + level meters under each tile
const key = (h, c) => `${h}|${c}`;
const saveSel = () => {
  const box = document.getElementById("selCount");
  const all = HOSTS.reduce((n, h) => n + h.channels.length, 0);
  box.classList.toggle("on", SEL.size > 0);
  if (SEL.size) {
    const exp = SELINFO.expires_at ? new Date(SELINFO.expires_at * 1000) : null;
    box.textContent = `선택 ${SEL.size}채널 — 명령 대상`;
    box.title = `공유 선택: 모든 Gang 화면과 OSC (/svcr/gang/sel/…) 가 같은 선택을 씁니다` +
      (SELINFO.by ? `\n마지막 변경: ${SELINFO.by}` : "") +
      (exp ? `\n변경 없으면 ${exp.toLocaleTimeString("ko-KR", { hour12: false })} 에 자동 해제 (${SELINFO.timeout_min}분)` : "");
  } else {
    box.textContent = `선택 없음 — 일괄 적용 대상: 전체 ${all}채널`;
    box.title = "녹화 시작 / 정지는 선택한 채널에만 동작합니다. 입력확인 / 전송 / TEST ALL, RESET TAKE, 태그, target path 는 선택이 없으면 전체 채널에 적용";
  }
  if (typeof updateScopeNote === "function") updateScopeNote();
};
// change the shared selection: shown at once, then confirmed by the server (SSE gang_sel)
async function selOp(op, keys = []) {
  if (op === "clear") SEL.clear();
  else for (const k of keys) {
    if (op === "add" || (op === "toggle" && !SEL.has(k))) SEL.add(k); else SEL.delete(k);
  }
  saveSel(); render();
  if (SEL_LOCAL) return lsSet("gang.sel", [...SEL]);
  try { applySel(await api("POST", "/api/v1/gang/selection", { op, keys, cid: CID })); }
  catch (e) { toast(`선택 저장 실패: ${e.message}`, true); }
}
function applySel(d) {
  if (!d || d.seq < SELINFO.seq) return;
  const first = SELINFO.seq < 0;
  if (!first && d.seq > SELINFO.seq && d.cid !== CID && d.by)
    toast(d.by === "timeout" ? "Gang 선택이 자동 해제되었습니다 (변경 없음)" : `Gang 선택이 다른 곳에서 바뀌었습니다 (${d.by}) — 선택 ${d.keys.length}채널`);
  SELINFO = d;
  SEL.clear(); d.keys.forEach(k => SEL.add(k));
  saveSel(); render();
}

function bar(label, pct, text) {
  pct = Math.max(0, Math.min(100, pct || 0));
  return el("span", { class: "mb" }, label, el("i", {}, el("u", { style: `width:${pct}%;${pct > 90 ? "background:var(--rec)" : ""}` })),
    el("b", { class: "mono" }, text ?? `${pct.toFixed(0)}%`));
}

function hostSys(h) {
  const s = h.sys;
  if (!s) return el("div", { class: "mini muted" }, h.online ? "-" : `오프라인: ${h.error}`);
  const kids = [bar("CPU", s.cpu), bar("RAM", s.mem)];
  (s.gpus || []).forEach((g, i) => kids.push(bar(`GPU${i}`, g.util, `${(g.util ?? 0).toFixed(0)}% / ENC ${(g.enc ?? 0).toFixed(0)}%`)));
  return el("div", { class: "mini" }, ...kids);
}

// REC / TARGET path slots: one display area per role. When a host has several rec (or
// target) paths the slot shows them in turn; a path wider than the slot (about one tile)
// scrolls once, and the next path follows when the scroll cycle is over.

// [{path, disk}] for a role; hosts older than the rec_paths/target_paths report fall back to
// every path of a disk that has the role
function rolePaths(h, role) { return diskRolePaths(h.sys && h.sys.disks, role); }

function pslot(role) {
  const s = { role, items: [], idx: 0, t0: 0,
    cnt: el("span", { class: "pcnt mono" }), mq: marquee("ppath"),
    fill: el("u"), free: el("b", { class: "mono" }) };
  s.node = el("div", { class: `pslot ${role}` },
    el("span", { class: `role ${role}` }, role === "rec" ? "REC" : "TARGET"), s.cnt, s.mq,
    el("span", { class: "mb" }, el("i", {}, s.fill), s.free));
  return s;
}

function pslotShow(s, restart) {
  const it = s.items[s.idx];
  s.node.classList.toggle("empty", !it);
  s.cnt.textContent = s.items.length > 1 ? `${s.idx + 1}/${s.items.length}` : "";
  if (restart) {
    s.t0 = performance.now(); s.mq._t0 = s.t0;
    s.node.classList.remove("swap"); void s.node.offsetWidth; s.node.classList.add("swap");
  }
  if (!it) { mqSet(s.mq, s.role === "rec" ? "rec path 없음" : "전송 대상 없음", ""); s.fill.style.width = "0"; s.free.textContent = ""; return; }
  const d = it.disk;
  const used = d.total ? Math.max(0, Math.min(100, (1 - d.free / d.total) * 100)) : 0;
  const tip = s.items.map((x, i) => `${i === s.idx ? "▶ " : "   "}${x.path}`).join("\n");
  mqSet(s.mq, it.path, `${s.role === "rec" ? "REC" : "TARGET"} 경로 (${s.items.length}개)\n${tip}`);
  s.fill.style.width = `${used}%`;
  s.fill.style.background = used > 90 ? "var(--rec)" : "";
  s.free.textContent = d.ok === false ? "확인 불가" : `${fmt.bytes(d.free)} 남음${d.est_sec ? " · " + fmt.longDur(d.est_sec) : ""}`;
}

function pslotUpdate(s, items) {
  const cur = s.items[s.idx] && s.items[s.idx].path;
  s.items = items;
  const i = items.findIndex(x => x.path === cur);
  const restart = i < 0;
  s.idx = i < 0 ? 0 : i;
  pslotShow(s, restart);
}

// one scroll cycle (or PSLOT_MIN_MS when the path fits) per path
function pslotTick() {
  const now = performance.now();
  for (const hn of HOSTN.values()) for (const s of hn.pslots || []) {
    if (s.items.length < 2) continue;
    if (now - s.t0 >= Math.max(PSLOT_MIN_MS, s.mq._dur || 0)) {
      s.idx = (s.idx + 1) % s.items.length;
      pslotShow(s, true);
    }
  }
}
setInterval(pslotTick, 250);

// Tiles and host sections are kept across renders and updated in place: the status arrives
// every second, and moving a playing <video> (live view) in the DOM makes Chrome pause it.
const TILES = new Map();   // "host|channel" -> {node, body}
const HOSTN = new Map();   // host id -> {sec, hd, sys, tiles}

function tile(h, c) {
  const k = key(h.id, c.id);
  const rec = c.state === "RECORDING";
  let t = TILES.get(k);
  if (!t) {
    t = { node: el("div", { onclick: () => selOp(SEL.has(k) ? "remove" : "add", [k]) }),
          body: el("div", { class: "tbody" }) };
    t.node.append(t.body);
    TILES.set(k, t);
  }
  t.seen = true;
  // persistent marquee: rebuilt tile bodies re-use it, so the scroll is not restarted
  if (!t.target) t.target = marquee("gtarget");
  mqSet(t.target, `→ ${c.target_path || "-"}`, `target: ${c.target_path || "미지정"}`);
  // tag: long names scroll (marquee) instead of being cut off
  if (!t.tag) t.tag = marquee("gtag");
  const sessDiff = rec && c.session_tag && c.session_tag !== c.tag;
  mqSet(t.tag, `태그: ${c.tag || "-"}${sessDiff ? ` (녹화: ${c.session_tag})` : ""}`,
    `태그: ${c.tag || "없음"}${sessDiff ? `\n현재 녹화: ${c.session_tag} (변경은 다음 녹화부터)` : ""}`);
  t.node.className = `tile ${c.state}${SEL.has(k) ? " sel" : ""}`;
  t.body.replaceChildren(...[
    el("div", { class: "nm" }, el("input", { type: "checkbox", checked: SEL.has(k) || null }), c.name,
      el("span", { class: "muted mono" }, `#${c.id}`),
      c.take ? el("span", { class: "take" + (c.take_hold ? " hold" : ""),
        title: c.take_hold ? "take 번호: RESET 됨 — 다음 녹화가 [1]" : rec ? `지금 녹화의 take 번호 [${c.take}]` : `다음 녹화의 take 번호 [${c.take}]` },
        `TAKE [${c.take}]`) : null,
      el("span", { class: "grow" }),
      el("span", { class: `state ${c.state}` }, { RECORDING: "REC", MONITOR: "MON", STOPPED: "STOP" }[c.state] || c.state)),
    el("div", { class: "tc mono" + (rec ? " on" : "") }, rec ? fmt.dur(c.rec_elapsed) : "--:--:--"),
    el("div", { class: "bdg" },
      el("span", { class: "codec" }, c.codec_label || c.codec),
      ...tileToggles(h, c)),
    t.tag,
    t.target,
    c.reason ? el("div", { style: "font-size:11px;color:var(--warn)" }, c.reason) : null].filter(Boolean));
  // live view below the status (same width, only taller); appended once, never moved
  if (LIVE_ON) {
    const lv = liveNode(h, c);
    if (lv.parentNode !== t.node) t.node.append(lv);
  } else if (t.node.children.length > 1) t.node.lastChild.remove();
  return t.node;
}

// 입력확인 / TEST / 전송 switches on a tile: clicking one turns that function on or off for this
// channel only (explicit _on / _off from the state shown, not a blind toggle). The click does not
// change the tile selection. 전송 cannot be turned off while recording (server refuses: 409).
const TOGGLE_DEFS = [
  ["monitor", "입력확인", "mon", "녹화하지 않을 때도 프리뷰 / 레벨미터"],
  ["test", "TEST", "test", "DeckLink 대신 테스트 신호 (녹화 중 변경은 다음 녹화부터)"],
  ["transfer", "전송", "xmit", "녹화하면서 target path 로 복사"],
];
const PENDING = new Map();   // key|fn -> wanted value, until the host reports it (or 5 s)

function tileToggles(h, c) {
  const k = key(h.id, c.id);
  return TOGGLE_DEFS.map(([fn, label, cls, what]) => {
    let on = fn === "transfer" ? !!(c.transfer && c.transfer_allowed) : !!c[fn];
    const pk = `${k}|${fn}`, p = PENDING.get(pk);
    if (p && (p.want === on || Date.now() - p.t > 5000)) PENDING.delete(pk);
    const pending = PENDING.has(pk);
    if (pending) on = p.want;
    let lock = "";
    if (!h.online) lock = "호스트 오프라인";
    else if (fn === "transfer" && !c.transfer_allowed) lock = "이 코덱 / 전송 방식은 전송 불가";
    else if (fn === "transfer" && on && c.state === "RECORDING") lock = "녹화 중에는 전송을 끌 수 없습니다 (녹화 정지 후 변경)";
    const text = fn === "transfer" && !c.transfer_allowed ? "전송불가"
      : `${label} ${on ? "ON" : "OFF"}${lock && on ? " 🔒" : ""}`;
    return el("button", {
      type: "button", class: `tgl ${cls}${on ? " on" : ""}${pending ? " pending" : ""}${lock ? " locked" : ""}`,
      "aria-pressed": on ? "true" : "false", "aria-disabled": lock ? "true" : null,
      title: `${label}: ${on ? "켜짐" : "꺼짐"} — ${what}` + (lock ? `\n${lock}` : `\n클릭: ${on ? "끄기" : "켜기"} (이 채널만)`),
      onclick: ev => {
        ev.stopPropagation();
        if (lock) return toast(`${c.name}: ${lock}`, true);
        PENDING.set(pk, { want: !on, t: Date.now() });
        render();
        send(`${fn}_${on ? "off" : "on"}`, null, [{ host: h.id, channel: c.id }])
          .then(ok => { if (!ok) { PENDING.delete(pk); render(); } });
      },
    }, el("i"), text);
  });
}

// put `node` at position idx of parent without touching nodes that are already in place
function place(parent, node, idx) {
  if (parent.children[idx] !== node) parent.insertBefore(node, parent.children[idx] || null);
}

// the tile's persistent LiveView, pointed at the channel's preview on its own host's MediaMTX
function liveNode(h, c) {
  const v = liveView(key(h.id, c.id));
  let base = null;
  try {
    const u = new URL(h.url);
    if (h.host && h.host.whep_port) base = `${location.protocol === "https:" ? "https:" : u.protocol}//${u.hostname}:${h.host.whep_port}`;
  } catch { /* bad url */ }
  const on = h.online && c.preview && c.preview.active && (c.state === "MONITOR" || c.state === "RECORDING");
  const note = !h.online ? "오프라인" : !base ? "프리뷰 정보 없음 (호스트 버전 확인)"
    : c.preview && c.preview.paths ? (c.state === "STOPPED" ? "입력확인 꺼짐" : "프리뷰 없음") : "프리뷰 정보 없음 (호스트 버전 확인)";
  v.set(base, c.preview && c.preview.paths, c.pid, on, note);
  return v.node;
}

function render() {
  const root = document.getElementById("hosts");
  let empty = root.querySelector(":scope > .empty");
  if (!HOSTS.length) {
    if (!empty) root.append(el("div", { class: "muted empty" }, "등록된 호스트가 없습니다. '+ 호스트 등록' 으로 추가하세요."));
  } else if (empty) empty.remove();
  for (const t of TILES.values()) t.seen = false;
  const hostIds = new Set(HOSTS.map(h => h.id));
  for (const [id, hn] of HOSTN) if (!hostIds.has(id)) { hn.sec.remove(); HOSTN.delete(id); }
  HOSTS.forEach((h, hi) => {
    let hn = HOSTN.get(h.id);
    if (!hn) {
      hn = { sec: el("section"), hd: el("div", { class: "hd" }), sys: el("div"), tiles: el("div"),
             pslots: [pslot("rec"), pslot("target")] };
      hn.paths = el("div", { class: "pslots" }, ...hn.pslots.map(x => x.node));
      hn.sec.append(hn.hd, el("div", { class: "bd" }, hn.sys, hn.paths, hn.tiles));
      HOSTN.set(h.id, hn);
    }
    hn.sec.className = "panel host" + (h.online ? "" : " offline");
    hn.hd.replaceChildren(...[
      el("span", { class: "pill " + (h.online ? "ok" : "bad") }, h.online ? "ONLINE" : "OFFLINE"),
      el("span", { class: "hno mono", title: `호스트 번호 ${hi + 1} — OSC: /svcr/gang/${hi + 1}/…` }, `#${hi + 1}`),
      el("span", { class: "lbl" }, h.label),
      el("a", { href: h.url, target: "_blank", class: "mono" }, h.url),
      h.host && h.host.build ? buildBadge(h.host.build) : null,
      h.latency_ms !== null && h.latency_ms !== undefined ? el("span", { class: "muted" }, `${h.latency_ms} ms`) : null,
      h.online && h.sys ? clockPill(h.sys.clock) : null,
      el("span", { class: "grow" }),
      el("button", { class: "small", onclick: () => {
        const ks = h.channels.map(c => key(h.id, c.id)); const all = ks.every(k => SEL.has(k));
        selOp(all ? "remove" : "add", ks);
      } }, "이 호스트 선택"),
      el("button", { class: "small", onclick: () => editHost(h.id) }, "편집"),
      el("button", { class: "small danger", onclick: () => removeHost(h.id) }, "삭제")].filter(Boolean));
    hn.sys.replaceChildren(hostSys(h));
    hn.paths.style.display = h.sys ? "" : "none";
    if (h.sys) hn.pslots.forEach(x => pslotUpdate(x, rolePaths(h, x.role)));
    hn.tiles.className = "tiles" + (LIVE_ON ? " live" : "");
    h.channels.forEach((c, ci) => place(hn.tiles, tile(h, c), ci));
    // path slots are limited to two tile widths: tell the CSS the real (1fr) tile width
    const ft = hn.tiles.firstElementChild;
    if (ft && ft.offsetWidth && hn.tw !== ft.offsetWidth) { hn.tw = ft.offsetWidth; hn.sec.style.setProperty("--tw", `${hn.tw}px`); }
    place(root, hn.sec, hi);
  });
  for (const [k, t] of TILES) if (!t.seen) { t.node.remove(); TILES.delete(k); }
  renderAllChecks();
  if (LIVE_ON) liveSweep();
}

// 입력확인 / 전송 / TEST ALL: one checkbox each for the selected channels (or every channel when
// nothing is selected). checked = all on, unchecked = all off, indeterminate = mixed; each tile
// still has its own switch. The clicked value is held until the hosts report it (or 4 s).
// 전송 only counts channels whose codec / transfer mode allows it, and is never turned off on a
// channel that is recording (the host refuses that) — those stay on and are reported.
const ALL_DEFS = [
  { fn: "monitor", id: "monAll", label: "입력확인" },
  { fn: "transfer", id: "xferAll", label: "전송" },
  { fn: "test", id: "testAll", label: "TEST", note: "녹화 중인 채널은 다음 녹화부터" },
];
const ALL_PENDING = {};
function allScope(def) {
  const sc = scopeTargets();
  const items = sc.list.map(t => {
    const h = HOSTS.find(x => x.id === t.host);
    const c = h && h.online ? h.channels.find(x => x.id === t.channel) : null;
    return c && (def.fn !== "transfer" || c.transfer_allowed) ? { t, c } : null;
  }).filter(Boolean);
  return { ...sc, items };
}
function renderAllChecks() {
  for (const def of ALL_DEFS) {
    const box = document.getElementById(def.id);
    if (!box) continue;
    const { label, items } = allScope(def);
    const onN = items.filter(x => x.c[def.fn]).length;
    const p = ALL_PENDING[def.fn];
    const reached = p && items.every(x => !!x.c[def.fn] === p.want || (def.fn === "transfer" && !p.want && x.c.state === "RECORDING"));
    if (p && (Date.now() - p.t > 4000 || reached)) delete ALL_PENDING[def.fn];
    if (ALL_PENDING[def.fn]) { box.checked = p.want; box.indeterminate = false; }
    else {
      box.checked = items.length > 0 && onN === items.length;
      box.indeterminate = onN > 0 && onN < items.length;
    }
    box.parentElement.classList.toggle("on", box.checked);
    box.parentElement.title = `대상: ${label}${def.fn === "transfer" ? " 중 전송 가능한 채널" : ""} (${def.label} 켜짐 ${onN}/${items.length})\n` +
      `체크: 대상 채널 모두 켜기 · 해제: 모두 끄기 · 채널마다 다르면 '−' 표시\n각 채널 타일의 ${def.label} 버튼으로 따로 켜고 끌 수 있습니다` +
      (def.fn === "transfer" ? "\n녹화 중인 채널은 전송을 끌 수 없습니다 (켜진 채로 남음)" : def.note ? `\n${def.note}` : "");
  }
}
async function allCheckChanged(def, box) {
  const want = box.checked, sc = allScope(def);
  if (!sc.items.length) { box.checked = !want; render(); return toast(`${def.label}: 대상 채널이 없습니다`, true); }
  let items = sc.items, kept = 0;
  if (def.fn === "transfer" && !want) {
    items = sc.items.filter(x => x.c.state !== "RECORDING");
    kept = sc.items.length - items.length;
  }
  ALL_PENDING[def.fn] = { want, t: Date.now() };
  // tiles show the wanted state at once, like their own switches
  for (const x of items) PENDING.set(`${key(x.t.host, x.t.channel)}|${def.fn}`, { want, t: Date.now() });
  render();
  const keptMsg = kept ? ` — 녹화 중인 ${kept}채널은 전송 유지` : "";
  if (!items.length) return toast(`전송 OFF: 대상 채널이 모두 녹화 중입니다 (녹화 정지 후 변경)`, true);
  if (await send(`${def.fn}_${want ? "on" : "off"}`, null, items.map(x => x.t)))
    toast(`${def.label} ${want ? "ON" : "OFF"} → ${sc.label}${keptMsg}${def.note && want ? ` (${def.note})` : ""}`);
}

function setLive(on) {
  LIVE_ON = on; lsSet("gang.live", on);
  document.getElementById("liveChk").checked = on;
  if (!on) liveCloseAll();
  else if (!LIVE.raf) LIVE.raf = requestAnimationFrame(liveLoop);
  render();
}

function targets() {
  return [...SEL].map(s => { const [host, channel] = s.split("|"); return { host, channel: Number(channel) }; })
    .filter(t => HOSTS.some(h => h.id === t.host));
}

// target path / tag: the selected channels, or every registered channel when nothing is selected
function scopeTargets() {
  const t = targets();
  if (t.length) return { list: t, label: `선택한 ${t.length}채널` };
  const all = HOSTS.flatMap(h => h.channels.map(c => ({ host: h.id, channel: c.id })));
  return { list: all, label: `모든 호스트의 전체 ${all.length}채널` };
}

function updateScopeNote() {
  const n = document.getElementById("scopeNote");
  if (n) n.textContent = `적용 대상: ${scopeTargets().label}`;
}

async function send(action, value, list) {
  const t = list || targets();
  if (!t.length) return toast("선택된 채널이 없습니다", true);
  const res = document.getElementById("result");
  try {
    const r = await api("POST", "/api/v1/gang/command", { targets: t, action, value });
    const bad = [];
    for (const x of r.results) {
      if (!x.ok) bad.push(`${x.host}: ${x.error}`);
      else for (const y of (x.result.results || [])) if (!y.ok) bad.push(`${x.host} #${y.id ?? ""}: ${y.error}`);
    }
    res.innerHTML = "";
    if (bad.length) res.append(el("div", { class: "err-box" }, bad.join("\n")));
    else toast(`${action} → ${t.length}채널 전송됨`);
    return !bad.length;
  } catch (e) { toast(e.message, true); return false; }
}

// host registration ------------------------------------------------------------
async function saveHosts(hosts) {
  GCFG = await api("PUT", "/api/v1/gang/hosts", hosts);
}

function hostDialog(existing) {
  const url = el("input", { type: "text", value: existing ? existing.url : "http://", style: "width:100%" });
  const label = el("input", { type: "text", value: existing ? existing.label : "", placeholder: "표시 이름", style: "width:100%" });
  const list = el("div", { style: "display:grid;gap:4px;margin-top:8px" });
  let probed = null;
  const probe = async () => {
    list.innerHTML = "확인 중…";
    try {
      probed = await api("GET", `/api/v1/gang/probe?url=${encodeURIComponent(url.value.trim())}`);
      if (!label.value) label.value = probed.host.name;
      list.innerHTML = "";
      const sel = existing && existing.channels ? new Set(existing.channels) : null;
      for (const c of probed.channels) {
        list.append(el("label", { class: "chk" }, el("input", { type: "checkbox", value: c.id,
          checked: !sel || sel.has(c.id) || null }), `#${c.id} ${c.name} — ${c.codec_label}`));
      }
      if (!probed.channels.length) list.append(el("div", { class: "muted" }, "채널 없음"));
    } catch (e) { list.innerHTML = ""; list.append(el("div", { class: "err-box" }, e.message)); probed = null; }
  };
  if (existing) probe();
  modal(existing ? "호스트 편집" : "호스트 등록", el("div", { style: "display:grid;gap:8px" },
    el("div", {}, "호스트 URL (SVCR 서버)"), el("div", { class: "row" }, url, el("button", { onclick: probe }, "연결 확인")),
    el("div", {}, "이름"), label,
    el("div", { class: "muted" }, "제어할 채널 선택"), list), [
    { label: "취소" },
    { label: "저장", cls: "primary", action: async () => {
      if (!probed) { toast("먼저 연결 확인을 하세요", true); return true; }
      const ids = [...list.querySelectorAll("input:checked")].map(i => Number(i.value));
      const entry = { id: existing ? existing.id : "", label: label.value.trim(), url: url.value.trim().replace(/\/$/, ""),
        channels: ids.length === probed.channels.length ? null : ids };
      const hosts = GCFG.hosts.filter(h => !existing || h.id !== existing.id);
      hosts.push(entry);
      try { await saveHosts(hosts); toast("저장됨"); } catch (e) { toast(e.message, true); return true; }
    } }]);
}

function editHost(id) { hostDialog(GCFG.hosts.find(h => h.id === id)); }
async function removeHost(id) {
  const h = GCFG.hosts.find(x => x.id === id);
  if (!h || !confirm(`${h.label || h.url} 을(를) 등록 해제할까요?`)) return;
  try { await saveHosts(GCFG.hosts.filter(x => x.id !== id)); } catch (e) { toast(e.message, true); }
}

// theme: one button cycles WHITE -> DARK -> PINK -> BROWN -> YELLOW (remembered per browser)
const THEMES = ["white", "dark", "pink", "brown", "yellow"];
function setTheme(t) {
  if (!THEMES.includes(t)) t = "dark";
  document.documentElement.dataset.theme = t;
  lsSet("gang.theme", t);
  document.getElementById("themeBtn").textContent = `🎨 ${t.toUpperCase()}`;
}

// boot ------------------------------------------------------------------------------
(async function boot() {
  clockTick(document.getElementById("clock"));
  showBuild("build");
  showHostBadge("hostBadge");
  document.getElementById("liveChk").onchange = e => setLive(e.target.checked);
  const r = await api("GET", "/api/v1/gang");
  HOSTS = r.hosts; GCFG = r.config;
  try { applySel(await api("GET", "/api/v1/gang/selection")); }
  catch (e) {
    SEL_LOCAL = true;
    lsGet("gang.sel", []).forEach(k => SEL.add(k));
    console.warn("gang selection API unavailable - selection kept in this browser", e);
  }
  saveSel(); setLive(LIVE_ON);
  subscribe(["gang", "gang_sel"], { gang: hosts => { HOSTS = hosts; render(); saveSel(); }, gang_sel: applySel });
  setInterval(async () => { try { GCFG = (await api("GET", "/api/v1/gang")).config; } catch { /* ignore */ } }, 10000);
  setTheme(lsGet("gang.theme", "dark"));
  document.getElementById("themeBtn").onclick = () => {
    const cur = document.documentElement.dataset.theme;
    setTheme(THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length]);
  };
  document.getElementById("addHost").onclick = () => hostDialog(null);
  document.getElementById("selAll").onclick = () => selOp("add", HOSTS.flatMap(h => h.channels.map(c => key(h.id, c.id))));
  document.getElementById("selNone").onclick = () => selOp("clear");
  for (const b of document.querySelectorAll("[data-act]")) b.onclick = () => send(b.dataset.act, null);
  for (const def of ALL_DEFS) {
    const box = document.getElementById(def.id);
    box.onchange = () => allCheckChanged(def, box);
  }
  document.getElementById("takeReset").onclick = async () => {
    const sc = scopeTargets();
    if (await send("take_reset", null, sc.list)) toast(`take 번호 → 1: ${sc.label} (녹화 중인 채널은 다음 녹화부터)`);
  };
  document.getElementById("pickTarget").onclick = pickTargetPath;
  document.getElementById("applyTag").onclick = async () => {
    const tag = document.getElementById("tagInput").value.trim();
    const sc = scopeTargets();
    if (!sc.list.length) return toast("등록된 채널이 없습니다", true);
    await send("set_tag", tag, sc.list);
    toast(`태그 ${tag ? `'${tag}'` : "삭제"} → ${sc.label} (다음 녹화부터 적용)`);
  };
  document.getElementById("tagInput").addEventListener("keydown", e => { if (e.key === "Enter") document.getElementById("applyTag").click(); });
  updateScopeNote();
})();

// ---------------------------------------------------------------- target path picker
// Browse folders on one reference host, then apply the chosen path to the target channels
// on every host. Afterwards each target host is checked for the folder (warn if missing).
function pickTargetPath() {
  const online = HOSTS.filter(h => h.online);
  if (!online.length) return toast("온라인 호스트가 없습니다", true);
  const sc = scopeTargets();
  if (!sc.list.length) return toast("등록된 채널이 없습니다", true);
  const hostSel = el("select", {}, ...online.map(h => el("option", { value: h.id }, `${h.label} (${h.url})`)));
  const cur = el("input", { type: "text", style: "width:100%" });
  const list = el("div", { style: "display:grid;gap:2px;max-height:45vh;overflow:auto;margin-top:6px" });
  const firstCh = HOSTS.find(h => h.id === hostSel.value)?.channels[0];
  const wstat = el("div", { class: "wstat" });
  let curWritable = false;
  const browse = (hostId, path) =>
    api("GET", `/api/v1/gang/browse?host=${encodeURIComponent(hostId)}&path=${encodeURIComponent(path)}&check_write=true`);
  const load = async (path) => {
    list.replaceChildren(el("div", { class: "muted" }, "불러오는 중…"));
    wstat.className = "wstat"; wstat.textContent = "쓰기 확인 중…"; curWritable = false;
    try {
      const r = await browse(hostSel.value, path);
      cur.value = r.path;
      curWritable = !!r.writable;
      wstat.className = "wstat " + (r.writable ? "ok" : "bad");
      wstat.textContent = r.writable ? "✓ 쓰기 가능 (기준 호스트에서 테스트 파일 생성/삭제 성공)"
        : `✗ 쓰기 불가: ${r.write_error || "권한 없음"}`;
      list.replaceChildren();
      if (r.parent !== null) list.append(el("button", { class: "small", style: "text-align:left", onclick: () => load(r.parent) }, "⬆ .."));
      for (const d of r.dirs) list.append(el("button", { class: "small", style: "text-align:left",
        onclick: () => load((r.path === "/" ? "" : r.path) + "/" + d) }, "📁 " + d));
      if (!r.dirs.length) list.append(el("div", { class: "muted" }, "(하위 폴더 없음)"));
    } catch (e) {
      list.replaceChildren(el("div", { class: "err-box" }, e.message));
      wstat.className = "wstat bad"; wstat.textContent = "✗ 폴더를 열 수 없습니다";
    }
  };
  hostSel.addEventListener("change", () => load(cur.value || "/"));
  cur.addEventListener("change", () => load(cur.value));
  modal("target path 일괄 변경", el("div", { style: "display:grid;gap:8px" },
    el("div", { class: "muted" }, "기준 호스트에서 폴더를 찾아 고르면, 그 경로가 아래 대상 채널 모두에 적용됩니다."),
    el("label", { class: "f" }, "기준 호스트", hostSel),
    el("label", { class: "f" }, "경로", cur), wstat, list,
    el("div", {}, "적용 대상: ", el("b", {}, sc.label))), [
    { label: "취소" },
    { label: "이 경로로 일괄 변경", cls: "primary", action: async () => {
      const path = cur.value.trim();
      if (!path.startsWith("/")) { toast("절대 경로를 고르세요", true); return true; }
      if (!curWritable) { toast("기준 호스트에서 쓰기할 수 없는 경로입니다", true); return true; }
      // test the folder on every target host first; apply only where it exists and is writable
      const hostIds = [...new Set(sc.list.map(t => t.host))];
      const bad = {};
      await Promise.all(hostIds.map(async id => {
        try {
          const r = await browse(id, path);
          if (!r.writable) bad[id] = `쓰기 불가 (${r.write_error || "권한 없음"})`;
        } catch (e) { bad[id] = "폴더 없음/접속 불가"; }
      }));
      const okList = sc.list.filter(t => !bad[t.host]);
      if (okList.length) await send("set_target_path", path, okList);
      const label = id => HOSTS.find(h => h.id === id)?.label || id;
      if (Object.keys(bad).length) {
        document.getElementById("result").replaceChildren(el("div", { class: "err-box" },
          `target path '${path}' 를 ${okList.length}채널에 적용했습니다.\n` +
          "다음 호스트는 그 폴더에 쓸 수 없어 제외했습니다 (마운트/권한 확인 필요):\n" +
          Object.entries(bad).map(([id, why]) => ` - ${label(id)}: ${why}`).join("\n")));
      } else {
        document.getElementById("result").replaceChildren();
        toast(`target path → ${path} (${sc.label}, 모든 호스트 쓰기 확인)`);
      }
    } }]);
  load(firstCh && firstCh.target_path ? firstCh.target_path : "/");
}
