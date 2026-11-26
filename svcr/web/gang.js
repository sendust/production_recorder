"use strict";
// Gang controller: registered channels of several SVCR hosts, batch control.

const SEL = new Set(lsGet("gang.sel", []));   // "hostId|channelId"
let HOSTS = [], GCFG = { hosts: [] };
const key = (h, c) => `${h}|${c}`;
const saveSel = () => { lsSet("gang.sel", [...SEL]); document.getElementById("selCount").textContent = `선택 ${SEL.size}채널`; };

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
  for (const d of s.disks || []) {
    const used = d.total ? (1 - d.free / d.total) * 100 : 0;
    kids.push(bar(d.paths.join(","), used, `${fmt.bytes(d.free)} 남음${d.est_sec ? " · " + fmt.longDur(d.est_sec) : ""}`));
  }
  return el("div", { class: "mini" }, ...kids);
}

function tile(h, c) {
  const k = key(h.id, c.id);
  const rec = c.state === "RECORDING";
  const t = el("div", { class: `tile ${c.state}${SEL.has(k) ? " sel" : ""}`, onclick: () => {
    SEL.has(k) ? SEL.delete(k) : SEL.add(k); saveSel(); render();
  } },
    el("div", { class: "nm" }, el("input", { type: "checkbox", checked: SEL.has(k) || null }), c.name,
      el("span", { class: "muted mono" }, `#${c.id}`), el("span", { class: "grow" }),
      el("span", { class: `state ${c.state}` }, { RECORDING: "REC", MONITOR: "MON", STOPPED: "STOP" }[c.state] || c.state)),
    el("div", { class: "mono", style: rec ? "color:#ff5b61;font-weight:700" : "" }, rec ? fmt.dur(c.rec_elapsed) : "--:--:--"),
    el("div", { class: "bdg" },
      el("span", {}, c.codec_label || c.codec),
      el("span", { class: c.monitor ? "on" : "" }, "입력확인"),
      el("span", { class: c.test ? "on" : "" }, "TEST"),
      el("span", { class: c.transfer && c.transfer_allowed ? "on" : "" }, c.transfer_allowed ? "전송" : "전송불가")),
    el("div", { class: "muted mono", style: "font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap",
      title: c.target_path || "" }, `→ ${c.target_path || "-"}`),
    c.reason ? el("div", { style: "font-size:11px;color:var(--warn)" }, c.reason) : null);
  return t;
}

function render() {
  const root = document.getElementById("hosts");
  root.innerHTML = "";
  if (!HOSTS.length) root.append(el("div", { class: "muted" }, "등록된 호스트가 없습니다. '+ 호스트 등록' 으로 추가하세요."));
  for (const h of HOSTS) {
    const sec = el("section", { class: "panel host" + (h.online ? "" : " offline") },
      el("div", { class: "hd" },
        el("span", { class: "pill " + (h.online ? "ok" : "bad") }, h.online ? "ONLINE" : "OFFLINE"),
        el("span", { class: "lbl" }, h.label),
        el("a", { href: h.url, target: "_blank", class: "mono" }, h.url),
        h.latency_ms !== null && h.latency_ms !== undefined ? el("span", { class: "muted" }, `${h.latency_ms} ms`) : null,
        el("span", { class: "grow" }),
        el("button", { class: "small", onclick: () => {
          const ks = h.channels.map(c => key(h.id, c.id)); const all = ks.every(k => SEL.has(k));
          ks.forEach(k => all ? SEL.delete(k) : SEL.add(k)); saveSel(); render();
        } }, "이 호스트 선택"),
        el("button", { class: "small", onclick: () => editHost(h.id) }, "편집"),
        el("button", { class: "small danger", onclick: () => removeHost(h.id) }, "삭제")),
      el("div", { class: "bd" }, hostSys(h), el("div", { class: "tiles" }, ...h.channels.map(c => tile(h, c)))));
    root.append(sec);
  }
}

function targets() {
  return [...SEL].map(s => { const [host, channel] = s.split("|"); return { host, channel: Number(channel) }; })
    .filter(t => HOSTS.some(h => h.id === t.host));
}

async function send(action, value, confirmMsg) {
  const t = targets();
  if (!t.length) return toast("선택된 채널이 없습니다", true);
  if (confirmMsg && !confirm(`${confirmMsg} (${t.length}채널)`)) return;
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
  } catch (e) { toast(e.message, true); }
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

// boot ------------------------------------------------------------------------------
(async function boot() {
  clockTick(document.getElementById("clock"));
  const r = await api("GET", "/api/v1/gang");
  HOSTS = r.hosts; GCFG = r.config;
  saveSel(); render();
  subscribe(["gang"], { gang: hosts => { HOSTS = hosts; render(); } });
  setInterval(async () => { try { GCFG = (await api("GET", "/api/v1/gang")).config; } catch { /* ignore */ } }, 10000);
  document.getElementById("addHost").onclick = () => hostDialog(null);
  document.getElementById("selAll").onclick = () => { HOSTS.forEach(h => h.channels.forEach(c => SEL.add(key(h.id, c.id)))); saveSel(); render(); };
  document.getElementById("selNone").onclick = () => { SEL.clear(); saveSel(); render(); };
  for (const b of document.querySelectorAll("[data-act]")) b.onclick = () => send(b.dataset.act, null, b.dataset.confirm);
  document.getElementById("applyTarget").onclick = () => {
    const p = document.getElementById("targetPath").value.trim();
    if (!p.startsWith("/")) return toast("절대 경로를 입력하세요", true);
    send("set_target_path", p, `target path 를 '${p}' 로 변경할까요?`);
  };
})();
