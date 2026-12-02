"use strict";
// Time sync page: chrony status / clock-source quality (polled every 3 s) and the
// svcr-managed chrony settings (clock sources, exclusive mode, NTP server role).
// Edits live in EDIT and are written to chrony only by "chrony 에 적용".

let ST = null, EDIT = null, DIRTY = false;
const setDirty = v => { DIRTY = v; document.getElementById("dirty").style.display = v ? "" : "none"; };
window.addEventListener("beforeunload", e => { if (DIRTY) { e.preventDefault(); e.returnValue = ""; } });
const ago = s => s === null || s === undefined ? "-" : s < 120 ? `${Math.round(s)}초 전` : s < 7200 ? `${Math.round(s / 60)}분 전` : `${(s / 3600).toFixed(1)}시간 전`;
const kv = (k, v, help) => el("div", { class: "kv" },
  el("div", { class: "k" }, el("span", {}, k), help ? helpTip(help) : null), el("div", { class: "v" }, v));
const gpill = q => el("span", { class: `pill ${q.cls}` }, q.label);

const PRECISION_HELP = "정밀도 = |현재 offset| + RMS offset + 기준 소스의 측정 표준편차. 이 호스트 시계가 clock source 를 " +
  "얼마나 가깝게 따라가는지. 같은 LAN 소스를 쓰는 호스트끼리는 대략 이 값들의 합 이내로 맞음.\n\n" +
  "등급: 우수 ≤ 0.5 ms · 양호 ≤ 2 ms · 보통 ≤ 8 ms · 불량 > 8 ms. 59.94i 한 프레임 = 33.4 ms 이므로 " +
  "프레임 정확 동기 시작(NTP 시작)에는 '양호' 이상을 권장 (오차가 클수록 호스트끼리 이웃 프레임을 고를 확률이 커짐).";

function renderStatus() {
  const s = ST.summary, t = ST.tracking;
  document.getElementById("gradePill").replaceChildren(clockPill(s, "시계"));
  document.getElementById("updated").textContent = `갱신 ${new Date().toLocaleTimeString()}`;
  const td = ST.timedatectl || {};
  const rows = [
    kv("chrony", s.running ? el("span", { class: "pill ok" }, "실행 중") : el("span", { class: "pill bad" }, "응답 없음 (chronyd 정지?)")),
    kv("시계 품질", el("span", {}, gpill(s), " ", s.text || ""), PRECISION_HELP),
  ];
  if (t) rows.push(
    kv("clock source", el("span", { class: "mono" }, `${s.source || t.ref_name}${s.source_ip ? ` (${s.source_ip})` : ""}` +
      (s.source_stratum != null ? ` · 소스 stratum ${s.source_stratum} → 이 호스트 stratum ${t.stratum}` : ` · 이 호스트 stratum ${t.stratum}`)),
      "현재 기준으로 선택된 소스 (chronyc tracking 의 Reference ID).\n\nstratum = 기준 시계(원자시계·GPS)로부터 몇 단계 떨어졌는지. " +
      "소스를 따라가는 호스트는 소스 + 1 (아래 '시간 소스 품질' 표의 stratum 은 소스 서버 자신의 값). " +
      "stratum 숫자는 정확도가 아님 — 정확도는 정밀도와 UTC 기준 최대 오차로 판단"),
    kv("정밀도", el("span", { class: "mono" }, `±${fmtMs(s.precision_ms)}  (offset ${fmtMs(s.offset_ms)} · RMS ${fmtMs(s.rms_ms)} · jitter ${fmtMs(s.jitter_ms)})`), PRECISION_HELP),
    kv("UTC 기준 최대 오차", el("span", { class: "mono" }, `${fmtMs(s.root_dist_ms)}  (root delay ${fmtMs((t.root_delay || 0) * 1000)} / 2 + dispersion ${fmtMs((t.root_dispersion || 0) * 1000)})`),
      "원자시계(stratum 1)까지 경로 전체의 최대 오차 한계. 인터넷 NTP 를 쓰면 수 ms. " +
      "호스트끼리의 상대 오차는 같은 소스를 따를 때 이보다 훨씬 작음 (gang 동기 시작에 중요한 건 상대 오차)."),
    kv("주파수 보정", el("span", { class: "mono" }, `${(t.freq_ppm ?? 0).toFixed(3)} ppm · 잔여 ${(t.resid_freq_ppm ?? 0).toFixed(3)} · skew ${(t.skew_ppm ?? 0).toFixed(3)} ppm`),
      "시스템 클럭 발진기의 빠르기/느리기 보정값. skew 가 작을수록 안정"),
    kv("마지막 갱신", el("span", { class: "mono" }, `${ago(s.update_age)} · 간격 ${t.update_interval ? Math.round(t.update_interval) + "초" : "-"} · leap ${t.leap}`)),
  );
  rows.push(kv("timedatectl", el("span", { class: "mono" },
    `NTP synchronized: ${td.ntp_synchronized === true ? "yes" : td.ntp_synchronized === false ? "no" : "?"} · timezone ${td.timezone || "?"}`),
    "NTP 동기 녹화 시작은 로컬 시각을 쓰므로 모든 호스트의 timezone 이 같아야 함"));
  document.getElementById("tracking").replaceChildren(...rows);

  const srcBox = document.getElementById("sources");
  if (!ST.sources.length) {
    srcBox.replaceChildren(el("div", { class: "muted" }, s.running ? "시간 소스가 없습니다." : "chrony 응답 없음"));
  } else {
    srcBox.replaceChildren(el("table", { class: "list" },
      el("tr", {}, ...["상태", "소스", "소스 stratum", "poll", "reach", "마지막 수신", "offset", "오차 범위", "std dev", "품질"].map(h => el("th", {}, h))),
      ...ST.sources.map(x => el("tr", {},
        el("td", { title: x.state_text }, el("b", { class: "mono" }, `${x.mode}${x.state}`), " ", el("span", { class: "muted" }, x.state_text)),
        el("td", { class: "mono" }, x.host ? `${x.host} (${x.name})` : x.name),
        el("td", { class: "mono" }, x.stratum),
        el("td", { class: "mono", title: `${2 ** x.poll} 초마다 질의` }, `${2 ** x.poll}s`),
        el("td", { class: "mono", title: `최근 8회 질의 중 응답 ${x.reach_ok}회 (octal ${x.reach.toString(8)})` }, `${x.reach_ok}/8`),
        el("td", { class: "mono" }, x.last_rx !== null ? ago(x.last_rx) : "-"),
        el("td", { class: "mono" }, fmtMs((x.offset ?? 0) * 1000)),
        el("td", { class: "mono" }, `±${fmtMs((x.error ?? 0) * 1000)}`),
        el("td", { class: "mono" }, x.stddev !== null && x.stddev !== undefined ? fmtMs(x.stddev * 1000) : "-"),
        el("td", {}, gpill(x.quality))))),
      el("div", { class: "muted", style: "margin-top:6px" },
        "상태: * 선택됨(기준) · + 결합 · - 제외 · ? 연결 안 됨 · x 오류 · ~ 불안정. reach = 최근 8회 질의 중 응답 수. " +
        "오차 범위 = 소스 자체의 root distance 를 포함한 측정 오차 한계"));
  }
  renderServerStats();
}

// ------------------------------------------------------------------ editable settings
function srcRow(src) {
  const res = el("span", { class: "muted mono" });
  const inp = (key, attrs) => {
    const i = el("input", { type: attrs.type || "text", ...attrs });
    i.value = src[key] ?? "";
    i.addEventListener("input", () => { src[key] = attrs.type === "number" ? (i.value === "" ? null : Number(i.value)) : i.value.trim(); setDirty(true); });
    return i;
  };
  const chk = (key, label, title) => {
    const c = el("input", { type: "checkbox" }); c.checked = !!src[key];
    c.addEventListener("change", () => { src[key] = c.checked; setDirty(true); });
    return el("label", { class: "chk", title }, c, label);
  };
  const test = async () => {
    if (!src.host) return toast("호스트를 입력하세요", true);
    res.textContent = "확인 중…"; res.className = "muted mono";
    try {
      const r = await api("POST", "/api/v1/timesync/probe", { host: src.host });
      res.className = "mono " + (r.ok ? "" : "bad");
      res.textContent = r.ok ? `✓ ${r.address} · stratum ${r.stratum} · offset ${fmtMs(r.offset_ms)} · 왕복 ${fmtMs(r.delay_ms)} · root ${fmtMs(r.root_delay_ms / 2 + r.root_disp_ms)}`
        : `✗ ${r.error}`;
      res.style.color = r.ok ? "var(--ok)" : "#ff6b6b";
    } catch (e) { res.textContent = `✗ ${e.message}`; res.style.color = "#ff6b6b"; }
  };
  return el("div", { class: "row", style: "padding:5px 0;border-bottom:1px solid var(--line)" },
    inp("host", { placeholder: "호스트 IP 또는 이름 (예: 10.10.108.103, time.kriss.re.kr)", style: "width:320px" }),
    chk("iburst", "iburst", "시작/재연결 시 빠르게 4회 연속 질의 → 수 초 안에 동기 (권장)"),
    chk("prefer", "prefer", "여러 소스 중 이 소스를 우선 선택"),
    el("span", { class: "muted" }, "poll"),
    inp("minpoll", { type: "number", placeholder: "min", style: "width:62px", title: "최소 질의 간격 2^n 초 (기본 6 = 64초). LAN 소스는 4 (16초) 정도 권장" }),
    inp("maxpoll", { type: "number", placeholder: "max", style: "width:62px", title: "최대 질의 간격 2^n 초 (기본 10 = 1024초). LAN 소스는 6 (64초) 정도 권장" }),
    el("button", { class: "small", onclick: test, title: "이 호스트에 NTP 질의 1회 (적용 전 확인)" }, "테스트"),
    el("button", { class: "small danger", onclick: () => { EDIT.sources.splice(EDIT.sources.indexOf(src), 1); setDirty(true); renderEdit(); } }, "삭제"),
    res);
}

function renderEdit() {
  const box = document.getElementById("srcEdit");
  const excl = el("input", { type: "checkbox" }); excl.checked = !!EDIT.exclusive;
  excl.addEventListener("change", () => { EDIT.exclusive = excl.checked; setDirty(true); renderEdit(); });
  const others = ST.other_sources || [];
  const fixed = others.filter(o => o.kind === "conf");
  box.replaceChildren(...[
    el("div", { class: "muted", style: "margin-bottom:6px" },
      `여기서 입력한 소스는 ${ST.paths.sources || "(sourcedir 없음)"} 에 저장됩니다. ` +
      "gang 으로 함께 녹화하는 호스트들은 같은 clock source (가능하면 같은 LAN 의 NTP 서버) 를 쓰는 것이 좋습니다."),
    ...EDIT.sources.map(srcRow),
    EDIT.sources.length ? null : el("div", { class: "muted", style: "padding:6px 0" }, "svcr 가 관리하는 소스 없음 (아래 기존 소스만 사용)"),
    el("div", { style: "margin-top:10px" },
      el("label", { class: "chk" }, excl, el("b", {}, "다른 시간 소스 끄기 (위 목록만 사용)")),
      helpTip(`켜면 ${ST.paths.sourcedir || "sourcedir"} 의 다른 *.sources 파일을 *.sources.svcr-off 로 이름을 바꿔 끕니다 ` +
        "(끄면 원래대로 복구). 격리된 네트워크에서 인터넷 NTP 대신 LAN 의 기준 호스트만 따르게 할 때 사용.\n\n" +
        "chrony.conf / conf.d 안의 server·pool 줄은 svcr 가 바꾸지 않습니다 (아래 목록에 '수정 불가' 로 표시).")),
    others.length ? el("div", { style: "margin-top:8px" },
      el("div", { class: "muted" }, "svcr 가 관리하지 않는 기존 소스:"),
      ...others.map(o => el("div", { class: "mono", style: `padding-left:12px;${o.disabled ? "opacity:.5;text-decoration:line-through" : ""}` },
        `${o.line}  `, el("span", { class: "muted" }, `— ${o.file}${o.kind === "conf" ? " (수정 불가)" : o.disabled ? " (꺼짐)" : ""}`)))) : null,
    EDIT.exclusive && fixed.length ? el("div", { class: "wstat bad", style: "margin-top:6px" },
      "⚠ chrony.conf / conf.d 의 소스는 '다른 소스 끄기' 로 꺼지지 않습니다. 필요하면 서버에서 직접 주석 처리하세요.") : null,
    EDIT.exclusive && !EDIT.sources.length && !EDIT.server.local ? el("div", { class: "wstat bad", style: "margin-top:6px" },
      "⚠ 소스가 하나도 없고 local stratum 도 꺼져 있으면 이 호스트 시계는 아무것도 따르지 않습니다.") : null].filter(Boolean));
  renderServerEdit();
}

function renderServerEdit() {
  const sv = EDIT.server;
  const chk = (key, label, onchange) => {
    const c = el("input", { type: "checkbox" }); c.checked = !!sv[key];
    c.addEventListener("change", () => { sv[key] = c.checked; setDirty(true); onchange && onchange(); });
    return el("label", { class: "chk" }, c, label);
  };
  const allow = el("textarea", { rows: 3, style: "width:420px;background:var(--field);border:1px solid var(--line);border-radius:5px;color:var(--text);font-family:var(--mono)",
    placeholder: "한 줄에 하나: 10.10.108.0/24, 10.10.108.5, all" });
  allow.value = (sv.allow || []).join("\n");
  allow.addEventListener("input", () => { sv.allow = allow.value.split(/[\s,]+/).filter(Boolean); setDirty(true); });
  const stratum = el("input", { type: "number", min: 1, max: 15, style: "width:70px" });
  stratum.value = sv.local_stratum ?? 10;
  stratum.addEventListener("input", () => { sv.local_stratum = Number(stratum.value); setDirty(true); });
  document.getElementById("serverEdit").replaceChildren(
    el("div", { class: "kvgrid" },
      kv("NTP 서버로 동작", chk("enabled", "다른 호스트에 시간 제공 (allow)", renderServerEdit),
        "켜면 chrony 가 아래 대역의 클라이언트에게 NTP(UDP 123) 로 시간을 제공합니다. " +
        "다른 호스트의 clock source 에 이 호스트 IP 를 넣으면 됨. 방화벽이 있으면 UDP 123 을 열어야 함."),
      kv("허용 대역 (allow)", allow, "NTP 질의를 받을 클라이언트 주소/대역. 예: 10.10.108.0/24. all = 모든 주소"),
      kv("자체 시계로 제공 (local)", chk("local", "상위 소스가 없어도 시간 제공 (local stratum)", renderServerEdit),
        "격리(isolation) 환경: 인터넷 NTP 가 없을 때 이 호스트의 시계를 기준으로 삼아 시간을 제공. " +
        "상위 소스와 동기 중이면 그 시간을, 동기가 끊기면 자체 시계를 local stratum 으로 제공.\n\n" +
        "한 네트워크에서 기준 호스트는 하나만 두는 것이 원칙 (여러 대면 orphan 사용)."),
      kv("local stratum", stratum, "자체 시계로 제공할 때 알릴 stratum (1~15, 기본 10). 실제 상위 소스보다 크게 둬서 진짜 NTP 가 있으면 그쪽이 우선되게 함"),
      kv("orphan 모드", chk("orphan", "orphan (여러 기준 호스트 중 하나만 자동 선택)"),
        "local stratum 을 켠 호스트가 여러 대일 때 서로 peer/server 로 등록해 두면, 상위 소스를 잃었을 때 " +
        "그중 하나(Reference ID 가 가장 작은 호스트)만 기준이 되고 나머지는 그 호스트를 따름")),
    el("div", { class: "muted", style: "margin-top:6px" },
      `저장 위치: ${ST.paths.server || "(confdir 없음)"}. 서버 역할을 바꾸면 chrony 를 재시작합니다 (시계는 점프하지 않음, 소스 재동기에 수 초).`),
    el("div", { id: "srvPort", class: "portchk" }),
    el("div", { id: "srvStats", style: "margin-top:10px" }));
  renderServerStats();
}

// UDP 123: is chronyd bound to it, and does the firewall let other hosts in
function renderPort() {
  const box = document.getElementById("srvPort");
  const pc = ST && ST.server && ST.server.port;
  if (!box) return;
  if (!pc || pc.port === undefined) { box.replaceChildren(el("div", { class: "muted" }, "UDP 123 포트 상태: 확인 중… (서버 재시작 후 표시)")); return; }
  const want = !!(ST.settings.server && ST.settings.server.enabled);
  const fw = pc.firewall || {};
  const pill = (cls, text, title) => el("span", { class: `pill ${cls}`, title: title || "" }, text);
  const binds = pc.binds.map(b => `${b.proc || "?"} ${b.addr.includes(":") ? `[${b.addr}]` : b.addr}:${pc.port}`).join(", ");
  const listen = pc.listening
    ? pill("ok", `● 수신 대기 중`, binds)
    : pill(want ? "bad" : "off", want ? "● 수신 안 함" : "○ 수신 안 함 (서버 역할 꺼짐)",
        want ? "NTP 서버 역할이 켜져 있는데 UDP 123 에 바인드된 소켓이 없음 - chrony 재시작/로그 확인" : "");
  const fwPill = fw.open === true ? pill("ok", "● 방화벽 열림")
    : fw.open === false ? pill("bad", "● 방화벽 차단")
    : pill("warn", "? 방화벽 확인 불가");
  const ok = pc.listening && fw.open === true;
  box.replaceChildren(...[
    el("div", { class: "portrow" },
      el("b", {}, `UDP ${pc.port} 포트`),
      listen, fwPill,
      el("span", { class: "pill " + (ok ? "ok" : want ? "bad" : "off") },
        ok ? "✔ 다른 호스트에서 접속 가능" : want ? "✖ 다른 호스트에서 접속 불가" : "— 사용 안 함")),
    el("div", { class: "muted mono", style: "font-size:12px" },
      [fw.tool ? `${fw.tool}: ${fw.detail}` : fw.detail, binds ? `소켓: ${binds}` : ""].filter(Boolean).join(" · ")),
    fw.rules && fw.rules.length ? el("div", { class: "muted mono", style: "font-size:12px" },
      "규칙: " + fw.rules.map(r => `${r.to} ${r.action} ${r.frm}`).join(" | ")) : null,
    fw.open === false && fw.hint ? el("div", { class: "mono", style: "font-size:12px;color:var(--warn)" }, `열기: ${fw.hint}`) : null].filter(Boolean));
}

function renderServerStats() {
  renderPort();
  const box = document.getElementById("srvStats");
  if (!box || !ST) return;
  const sv = ST.server;
  if (!sv.stats) { box.replaceChildren(el("div", { class: "muted" }, sv.note || "")); return; }
  box.replaceChildren(...[
    el("div", {}, `받은 NTP 요청 ${sv.stats.ntp_received} · 버림 ${sv.stats.ntp_dropped} · 클라이언트 ${sv.clients.length}`),
    sv.clients.length ? el("table", { class: "list", style: "margin-top:6px" },
      el("tr", {}, ...["클라이언트", "NTP 요청", "버림", "마지막 요청"].map(h => el("th", {}, h))),
      ...sv.clients.map(c => el("tr", {}, el("td", { class: "mono" }, c.host), el("td", { class: "mono" }, c.ntp_packets),
        el("td", { class: "mono" }, c.dropped), el("td", { class: "mono" }, ago(c.last_rx))))) : null].filter(Boolean));
}

// ------------------------------------------------------------------ load / apply
async function poll() {
  try { ST = await api("GET", "/api/v1/timesync"); renderStatus(); }
  catch (e) { document.getElementById("updated").textContent = `상태 읽기 실패: ${e.message}`; }
}

async function load() {
  ST = await api("GET", "/api/v1/timesync");
  EDIT = JSON.parse(JSON.stringify(ST.settings));
  document.getElementById("permNote").replaceChildren(ST.can_write ? "" :
    el("div", { class: "wstat bad", style: "margin-bottom:10px" },
      "⚠ 이 서버는 root 가 아니라서 chrony 설정을 바꿀 수 없습니다 (상태 보기만 가능). svcr2.service (root) 로 실행된 서버에서 적용하세요."));
  document.getElementById("apply").disabled = !ST.can_write;
  document.getElementById("makestep").disabled = !ST.can_write;
  renderStatus(); renderEdit(); setDirty(false);
}

async function apply() {
  const errBox = document.getElementById("errors");
  errBox.innerHTML = "";
  const before = ST.settings;
  const srvChange = JSON.stringify(before.server) !== JSON.stringify(EDIT.server);
  if (srvChange && !confirm("NTP 서버 역할이 바뀌어 chrony 를 재시작합니다 (시계 점프 없음, 재동기 수 초). 계속할까요?")) return;
  try {
    const r = await api("PUT", "/api/v1/timesync", EDIT);
    toast(r.changed ? `적용됨: ${r.messages.join(", ")}` : "변경 사항 없음");
    await load();
  } catch (e) {
    errBox.append(el("div", { class: "err-box" }, e.message.split("; ").join("\n")));
    window.scrollTo(0, 0);
  }
}

document.getElementById("apply").onclick = apply;
document.getElementById("revert").onclick = () => { if (!DIRTY || confirm("변경 내용을 버릴까요?")) load(); };
document.getElementById("addSrc").onclick = () => {
  EDIT.sources.push({ host: "", iburst: true, prefer: false, minpoll: null, maxpoll: null }); setDirty(true); renderEdit();
};
document.getElementById("makestep").onclick = async () => {
  if (!confirm("시스템 시계를 지금 NTP 시각으로 한 번에 맞춥니다 (offset 이 크면 시각이 점프). 계속할까요?")) return;
  try {
    await api("POST", "/api/v1/timesync/makestep");
    toast("시계를 맞췄습니다"); poll();
  } catch (e) {
    if (e.message.includes("녹화 중") && confirm(`${e.message}\n\n녹화 중 시계 점프는 NTP 동기 시작·예약 녹화 시각에 영향을 줍니다. 그래도 진행할까요?`)) {
      try { await api("POST", "/api/v1/timesync/makestep?force=true"); toast("시계를 맞췄습니다"); poll(); }
      catch (e2) { toast(e2.message, true); }
    } else toast(e.message, true);
  }
};

(async () => {
  try {
    const info = await api("GET", "/api/v1/info");
    document.getElementById("hostname").textContent = info.host || info.name || "";
  } catch { /* ignore */ }
  showBuild("build");
  clockTick(document.getElementById("clock"));
  await load().catch(e => toast(e.message, true));
  setInterval(poll, 3000);
})();
