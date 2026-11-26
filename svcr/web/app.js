"use strict";
// Main recorder page: channel cards, WebRTC preview, audio meters, control.

const S = { info: null, cards: {}, whepPort: 8889, audioCtx: null };
const METER_MIN_DB = -60, METER_MAX_DB = 0;

// ------------------------------------------------------------------ audio
function audioCtx() {
  if (!S.audioCtx) S.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  return S.audioCtx;
}
document.addEventListener("click", () => { if (S.audioCtx && S.audioCtx.state === "suspended") S.audioCtx.resume(); });

const dbToFrac = db => Math.max(0, Math.min(1, (db - METER_MIN_DB) / (METER_MAX_DB - METER_MIN_DB)));

// One rAF loop for all meters on the page (cheaper than one per channel).
function meterLoop(ts) {
  for (const c of Object.values(S.cards)) c.drawMeters(ts);
  requestAnimationFrame(meterLoop);
}

// ------------------------------------------------------------------ card
class Card {
  constructor(snap) {
    this.id = snap.id;
    this.readers = [];
    this.analysers = new Array(8).fill(null);
    this.levels = new Array(8).fill(0);
    this.peaks = new Array(8).fill(0);
    this.peakUntil = new Array(8).fill(0);
    this.lastTs = 0;
    this.previewOn = false;

    this.stateEl = el("span", { class: "state" }, "-");
    this.nameEl = el("span", { class: "name" });
    this.timeEl = el("span", { class: "rectime" }, "--:--:--");
    this.video = el("video", { muted: true, autoplay: true, playsinline: true });
    this.video.muted = true;
    this.ovl = el("div", { class: "ovl" }, "입력 확인 꺼짐");
    this.badge = el("span", { class: "badge" });
    this.meters = el("canvas", { class: "meters" });
    this.fileEl = el("div", { class: "file" });
    this.statsEl = el("div", { class: "muted mono" });
    this.xferEl = el("div");
    this.reasonEl = el("div", { class: "reason" });

    // File name tag ({tag} token). Applies from the next recording/file the channel starts.
    this.tagInput = el("input", { type: "text", class: "grow", placeholder: "파일명 태그 (예: 12시 뉴스)", maxlength: 50 });
    this.tagBtn = el("button", { class: "small", onclick: () => this.applyTag() }, "태그 적용");
    this.tagNote = el("span", { class: "muted", style: "font-size:11px" });
    this.tagInput.addEventListener("input", () => this.markTagDirty());
    this.tagInput.addEventListener("keydown", e => {
      if (e.key === "Enter") this.applyTag();
      if (e.key === "Escape") { this.tagInput.value = this.snap.tag || ""; this.markTagDirty(); this.tagInput.blur(); }
    });

    this.recBtn = el("button", { class: "rec bigbtn", onclick: () => this.act("rec_start") }, "● REC");
    this.stopBtn = el("button", { class: "bigbtn", onclick: () => this.stop() }, "■ STOP");
    this.monChk = this.check("입력확인", v => this.act(v ? "monitor_on" : "monitor_off"));
    this.testChk = this.check("TEST", v => this.act(v ? "test_on" : "test_off"));
    this.xferChk = this.check("전송", v => this.act(v ? "transfer_on" : "transfer_off"));

    this.node = el("div", { class: "card" },
      el("div", { class: "hd" }, this.stateEl, this.nameEl, el("span", { class: "id" }, `#${snap.id}`), this.timeEl),
      el("div", { class: "media" }, el("div", { class: "vid" }, this.video, this.ovl, this.badge), this.meters),
      el("div", { class: "info" }, this.fileEl, this.statsEl, this.xferEl),
      el("div", { class: "tagrow" }, this.tagInput, this.tagBtn, this.tagNote),
      this.reasonEl,
      el("div", { class: "ctrl" }, this.recBtn, this.stopBtn, this.monChk.label, this.testChk.label,
        this.xferChk.label, el("span", { class: "grow" }),
        el("button", { class: "small", onclick: () => openSchedules(this.id, this.snap) }, "예약"),
        el("button", { class: "small", onclick: () => openLog(this.id, this.snap) }, "로그")));
  }

  check(text, fn) {
    const input = el("input", { type: "checkbox" });
    input.addEventListener("change", () => fn(input.checked));
    const label = el("label", { class: "chk" }, input, text);
    return { input, label };
  }

  async act(action, value) {
    try { await api("POST", `/api/v1/channels/${this.id}/${action}`, value === undefined ? undefined : { value }); }
    catch (e) { toast(`${this.snap.name}: ${e.message}`, true); }
  }

  markTagDirty() {
    const dirty = this.tagInput.value.trim() !== (this.snap.tag || "");
    this.tagInput.classList.toggle("dirty", dirty);
    this.tagBtn.classList.toggle("primary", dirty);
  }

  async applyTag() {
    const v = this.tagInput.value.trim();
    await this.act("set_tag", v);
    toast(`${this.snap.name}: 태그 ${v ? `'${v}'` : "삭제"}${this.snap.record ? " — 다음 녹화부터 적용" : ""}`);
    this.tagInput.blur();
  }

  stop() {
    if (this.snap.state === "RECORDING" && !confirm(`${this.snap.name} 녹화를 정지할까요?`)) return;
    this.act("rec_stop");
  }

  update(s) {
    this.snap = s;
    this.node.className = `card ${s.state}`;
    this.stateEl.className = `state ${s.state}`;
    this.stateEl.textContent = { RECORDING: "REC", MONITOR: "MON", STOPPED: "STOP", STARTING: "START",
      STOPPING: "STOPPING", RETRY: "RETRY", ERROR: "ERROR" }[s.state] || s.state;
    this.nameEl.textContent = s.name;
    const rec = s.rec_started && s.record;
    this.timeEl.textContent = rec ? fmt.dur(s.rec_elapsed) : "--:--:--";
    this.timeEl.className = "rectime" + (rec ? " on" : "");
    this.badge.textContent = `${s.codec_label}${s.test ? " · TEST" : ""}${s.preview.vcodec === "h264_nvenc" ? " · NVENC" : ""}`;
    this.recBtn.classList.toggle("on", s.record);
    this.recBtn.disabled = s.record;
    this.stopBtn.disabled = !s.record;
    this.monChk.input.checked = s.monitor;
    this.testChk.input.checked = s.test;
    this.xferChk.input.checked = s.transfer && s.transfer_allowed;
    this.xferChk.input.disabled = !s.transfer_allowed;
    this.xferChk.label.classList.toggle("disabled", !s.transfer_allowed);
    this.xferChk.label.title = s.transfer_allowed ? `→ ${s.target_path || "(target 미지정)"}` : "이 코덱은 전송 불가";

    const f = s.current_file ? s.current_file.split("/").pop() : (s.files[0] ? s.files[0].path.split("/").pop() : "");
    this.fileEl.textContent = f ? (s.current_file ? "● " : "") + f : "-";
    this.fileEl.title = s.current_file || "";
    const p = s.progress || {};
    this.statsEl.textContent = s.mode
      ? `fps ${p.fps ?? "-"} · drop ${p.drop ?? 0} · dup ${p.dup ?? 0} · ${p.speed || "-"} · ${s.segment_enabled ? `seg ${s.segment_minutes}m` : "no seg"}${s.restarts ? ` · restart ${s.restarts}` : ""}`
      : (s.device || "장치 미지정");

    this.xferEl.innerHTML = "";
    const xs = s.transfer_status;
    if (xs && xs.jobs && xs.jobs.length) {
      const j = xs.jobs[xs.jobs.length - 1];
      this.xferEl.append(el("div", { class: "row muted" },
        el("span", {}, `전송 ${j.state} ${j.pct}% ${j.rate_mbps ? j.rate_mbps + " Mbps" : ""}`),
        j.error ? el("span", { style: "color:#ff6b6b" }, j.error) : null),
        el("div", { class: "xfer" }, el("i", { style: `width:${j.pct}%` })));
    }
    this.reasonEl.textContent = [s.reason, s.pending].filter(Boolean).join(" · ");
    // never overwrite what the operator is typing
    if (document.activeElement !== this.tagInput && !this.tagInput.classList.contains("dirty")) this.tagInput.value = s.tag || "";
    if (document.activeElement !== this.tagInput) this.markTagDirty();
    this.tagNote.textContent = s.record && s.session_tag && s.session_tag !== s.tag
      ? `현재 녹화: '${s.session_tag}'` : (s.record ? "변경은 다음 녹화부터" : "");
    this.ovl.textContent = s.preview.active ? "" : (s.mode ? "프리뷰 없음 (MediaMTX)" : (s.state === "RETRY" ? "재시도 대기" : "입력 확인 꺼짐"));
    this.setPreview(s.preview.active, s.preview.paths);
  }

  // ---------------- WebRTC preview
  setPreview(on, paths) {
    if (on === this.previewOn) return;
    this.previewOn = on;
    this.closeReaders();
    if (!on) return;
    // ffmpeg needs ~1-2 s before MediaMTX has the UDP streams; reader.js retries by itself.
    const base = `${location.protocol}//${location.hostname}:${S.whepPort}`;
    const vr = new MediaMTXWebRTCReader({
      url: `${base}/${paths.v}/whep`,
      onError: () => {},
      onTrack: ev => { if (ev.track.kind === "video") this.video.srcObject = ev.streams[0]; },
    });
    this.readers.push(vr);
    ["a12", "a34", "a56", "a78"].forEach((k, pairIdx) => {
      const r = new MediaMTXWebRTCReader({
        url: `${base}/${paths[k]}/whep`,
        onError: () => {},
        onTrack: ev => { if (ev.track.kind === "audio") this.attachAudio(ev.streams[0], pairIdx); },
      });
      this.readers.push(r);
    });
  }

  attachAudio(stream, pairIdx) {
    const ctx = audioCtx();
    // Chrome only feeds WebAudio from a remote stream that is also attached to a media element.
    const sink = new Audio(); sink.muted = true; sink.srcObject = stream; sink.play().catch(() => {});
    const src = ctx.createMediaStreamSource(stream);
    const split = ctx.createChannelSplitter(2);
    src.connect(split);
    for (let i = 0; i < 2; i++) {
      const an = ctx.createAnalyser();
      an.fftSize = 1024;
      split.connect(an, i);
      this.analysers[pairIdx * 2 + i] = { an, buf: new Float32Array(an.fftSize), src, sink };
    }
  }

  closeReaders() {
    for (const r of this.readers) { try { r.close(); } catch { /* ignore */ } }
    this.readers = [];
    for (const a of this.analysers) if (a) { try { a.src.disconnect(); a.sink.srcObject = null; } catch { /* ignore */ } }
    this.analysers = new Array(8).fill(null);
    this.levels.fill(0); this.peaks.fill(0);
    this.video.srcObject = null;
  }

  drawMeters(ts) {
    const cv = this.meters, dpr = window.devicePixelRatio || 1;
    const w = cv.clientWidth, h = cv.clientHeight;
    if (!w || !h) return;
    if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
      cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
    }
    const dt = this.lastTs ? (ts - this.lastTs) / 1000 : 0;
    this.lastTs = ts;
    const c = cv.getContext("2d");
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.fillStyle = "#07090c"; c.fillRect(0, 0, w, h);
    const top = 4, bot = 14, mh = h - top - bot;
    const bw = (w - 18) / 8;
    for (let i = 0; i < 8; i++) {
      const a = this.analysers[i];
      let target = 0;
      if (a) {
        a.an.getFloatTimeDomainData(a.buf);
        let sum = 0;
        for (let j = 0; j < a.buf.length; j++) sum += a.buf[j] * a.buf[j];
        const rms = Math.sqrt(sum / a.buf.length);
        target = dbToFrac(rms > 0 ? 20 * Math.log10(rms) : METER_MIN_DB);
      }
      const coeff = target > this.levels[i] ? 0.6 : 0.12;   // fast attack, slow release
      this.levels[i] += (target - this.levels[i]) * coeff;
      if (target >= this.peaks[i]) { this.peaks[i] = target; this.peakUntil[i] = ts + 1200; }
      else if (ts > this.peakUntil[i]) this.peaks[i] = Math.max(target, this.peaks[i] - 0.45 * dt);
      const x = 16 + i * bw + 1, bwi = bw - 2;
      c.fillStyle = "#151a21"; c.fillRect(x, top, bwi, mh);
      const lv = this.levels[i];
      // colour bands: green < -18 dBFS < yellow < -6 dBFS < red
      const y18 = dbToFrac(-18), y6 = dbToFrac(-6);
      const seg = (from, to, col) => {
        const a0 = Math.min(lv, from), a1 = Math.min(lv, to);
        if (a1 > a0) { c.fillStyle = col; c.fillRect(x, top + mh * (1 - a1), bwi, mh * (a1 - a0)); }
      };
      seg(0, y18, "#22b45a"); seg(y18, y6, "#e6c229"); seg(y6, 1, "#e5343b");
      if (this.peaks[i] > 0.01) {
        c.fillStyle = this.peaks[i] > y6 ? "#ff5b61" : "#e6e9ee";
        c.fillRect(x, top + mh * (1 - this.peaks[i]) - 1, bwi, 2);
      }
      c.fillStyle = "#8b94a3"; c.font = "9px monospace"; c.textAlign = "center";
      c.fillText(String(i + 1), x + bwi / 2, h - 3);
    }
    c.textAlign = "right"; c.font = "8px monospace";
    for (const db of [0, -6, -18, -30, -45]) {
      const y = top + mh * (1 - dbToFrac(db));
      c.fillStyle = "#8b94a3"; c.fillText(String(-db), 14, y + 3);
      c.fillStyle = "#ffffff18"; c.fillRect(16, y, w - 16, 1);
    }
  }
}

// ------------------------------------------------------------------ channels
function renderChannels(list) {
  const grid = document.getElementById("grid");
  const ids = new Set(list.map(s => s.id));
  for (const id of Object.keys(S.cards)) if (!ids.has(Number(id))) {
    S.cards[id].closeReaders(); S.cards[id].node.remove(); delete S.cards[id];
  }
  list.forEach((s, idx) => {
    let c = S.cards[s.id];
    if (!c) { c = S.cards[s.id] = new Card(s); }
    if (grid.children[idx] !== c.node) grid.insertBefore(c.node, grid.children[idx] || null);
    c.update(s);
  });
  if (!list.length) grid.innerHTML = '<div class="muted">활성화된 채널이 없습니다. <a href="/settings">설정</a>에서 채널을 추가하세요.</div>';
}

// ------------------------------------------------------------------ log
const logBox = () => document.getElementById("log");
function appendLogs(entries) {
  const box = logBox();
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 5;
  for (const e of entries) {
    const cls = e.msg.includes("[AUTO-RESTART]") ? "ar" : e.level;
    box.append(el("div", { class: cls }, `${e.time} ${e.level.padEnd(7)} ${e.src}: ${e.msg}`));
  }
  while (box.children.length > 600) box.firstChild.remove();
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function openLog(id, snap) {
  const pre = el("pre", { class: "log", style: "max-height:60vh" }, "loading…");
  const m = modal(`ffmpeg 로그 — ${snap.name}`, pre);
  try {
    const r = await api("GET", `/api/v1/channels/${id}/ffmpeg-log?lines=300`);
    pre.textContent = (r.cmd ? "$ " + r.cmd + "\n\n" : "") + (r.lines.join("\n") || "(실행 중인 ffmpeg 없음)");
  } catch (e) { pre.textContent = e.message; }
  return m;
}

// ------------------------------------------------------------------ schedules
const DAYS = ["월", "화", "수", "목", "금", "토", "일"];
let SCHEDULES = [];
function openSchedules(id, snap) {
  const tbody = el("tbody");
  const refresh = () => {
    tbody.innerHTML = "";
    for (const e of SCHEDULES.filter(x => x.channel === id)) {
      tbody.append(el("tr", {},
        el("td", {}, e.title || "-"),
        el("td", { class: "mono" }, `${e.start}–${e.end}`),
        el("td", {}, e.days.length ? e.days.map(d => DAYS[d]).join("") : e.date),
        el("td", {}, e.transfer === null || e.transfer === undefined ? "-" : e.transfer ? "전송" : "전송안함"),
        el("td", {}, el("span", { class: "pill " + (e.status === "active" ? "warn" : "") }, e.status)),
        el("td", {}, el("button", { class: "small danger", onclick: async () => {
          try { await api("DELETE", `/api/v1/schedules/${e.id}`); } catch (er) { toast(er.message, true); }
        } }, "삭제"))));
    }
    if (!tbody.children.length) tbody.append(el("tr", {}, el("td", { colspan: 6, class: "muted" }, "예약 없음")));
  };
  refresh();
  const today = new Date().toISOString().slice(0, 10);
  const f = {
    title: el("input", { type: "text", placeholder: "제목 (파일명 태그)" }),
    start: el("input", { type: "time", value: "09:00" }),
    end: el("input", { type: "time", value: "10:00" }),
    date: el("input", { type: "date", value: today }),
    transfer: el("select", {}, el("option", { value: "" }, "전송: 현재 설정 유지"),
      el("option", { value: "1" }, "전송 켜기"), el("option", { value: "0" }, "전송 끄기")),
  };
  const dayBoxes = DAYS.map((d, i) => { const c = el("input", { type: "checkbox", value: i }); return { c, l: el("label", { class: "chk" }, c, d) }; });
  const form = el("div", { style: "display:grid;gap:8px;margin-top:12px" },
    el("div", { class: "row" }, f.title, f.start, "~", f.end, f.transfer),
    el("div", { class: "row" }, "1회:", f.date, el("span", { class: "muted" }, "또는 매주:"), ...dayBoxes.map(d => d.l)),
    el("div", { class: "muted" }, "종료가 시작보다 이르면 자정을 넘기는 예약입니다. 예약은 자신이 시작한 녹화만 정지합니다."));
  const body = el("div", {}, el("table", { class: "list" },
    el("thead", {}, el("tr", {}, ...["제목", "시간", "날짜/요일", "전송", "상태", ""].map(t => el("th", {}, t)))), tbody), form);
  const unsub = setInterval(refresh, 1000);
  modal(`예약 녹화 — ${snap.name}`, body, [
    { label: "닫기", action: () => clearInterval(unsub) },
    { label: "예약 추가", cls: "primary", action: async () => {
      const days = dayBoxes.filter(d => d.c.checked).map(d => Number(d.c.value));
      try {
        await api("POST", "/api/v1/schedules", { channel: id, title: f.title.value, start: f.start.value,
          end: f.end.value, date: days.length ? "" : f.date.value, days,
          transfer: f.transfer.value === "" ? null : f.transfer.value === "1" });
        toast("예약 추가됨");
      } catch (e) { toast(e.message, true); }
      return true;
    } }]);
}

// ------------------------------------------------------------------ boot
async function boot() {
  clockTick(document.getElementById("clock"));
  try {
    S.info = await api("GET", "/api/v1/info");
    S.whepPort = S.info.mediamtx.whep_port;
    document.getElementById("hostname").textContent = S.info.name;
    document.title = `${S.info.name} — SVCR`;
  } catch { /* server down */ }
  const sys = new SysPanel(document.getElementById("sysBody"));
  await sys.loadHistory();
  const modeBtn = document.getElementById("sysMode");
  modeBtn.textContent = `표시: ${sys.mode}`;
  modeBtn.onclick = () => { modeBtn.textContent = `표시: ${sys.cycleMode()}`; };
  const collapse = (btnId, panelId, key) => {
    const p = document.getElementById(panelId), b = document.getElementById(btnId);
    const set = v => { p.classList.toggle("collapsed", v); b.textContent = v ? "펼치기" : "접기"; lsSet(key, v); };
    set(lsGet(key, false));
    b.onclick = () => set(!p.classList.contains("collapsed"));
  };
  collapse("sysToggle", "sysPanel", "ui.sysCollapsed");
  collapse("logToggle", "logPanel", "ui.logCollapsed");

  const batch = async (action, confirmMsg) => {
    if (confirmMsg && !confirm(confirmMsg)) return;
    try { await api("POST", "/api/v1/batch", { channels: "all", action }); } catch (e) { toast(e.message, true); }
  };
  document.getElementById("recAll").onclick = () => batch("rec_start", "모든 채널 녹화를 시작할까요?");
  document.getElementById("stopAll").onclick = () => batch("rec_stop", "모든 채널 녹화를 정지할까요?");
  document.getElementById("monAll").onclick = () => batch("monitor_on");
  document.getElementById("monNone").onclick = () => batch("monitor_off");

  const pills = document.getElementById("pills");
  subscribe(["channels", "sysinfo", "log", "schedules"], {
    channels: renderChannels,
    sysinfo: s => sys.update(s),
    log: appendLogs,
    schedules: l => { SCHEDULES = l; },
  }, ok => {
    pills.innerHTML = "";
    pills.append(el("span", { class: "pill " + (ok ? "ok" : "bad") }, ok ? "서버 연결" : "서버 끊김"));
    if (S.info) {
      pills.append(el("span", { class: "pill " + (S.info.mediamtx.reachable ? "ok" : "bad") }, "MediaMTX"),
        el("span", { class: "pill " + (S.info.nvenc.available ? "ok" : "warn") }, S.info.nvenc.available ? "NVENC" : "x264"),
        el("span", { class: "pill" }, `전송: ${S.info.transfer_method}`));
    }
  });
  try { SCHEDULES = await api("GET", "/api/v1/schedules"); } catch { /* ignore */ }
  requestAnimationFrame(meterLoop);
}
boot();
