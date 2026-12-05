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

// Enter applies the input — also while a Korean IME is composing: the Enter that ends the
// composition arrives as keydown with isComposing (value not final yet), so wait for
// compositionend and apply once.
function onEnter(input, fn) {
  let pending = false, last = 0;
  const fire = () => { const t = Date.now(); if (t - last < 300) return; last = t; fn(); };
  input.addEventListener("keydown", e => {
    if (e.key !== "Enter" && e.keyCode !== 13) return;
    e.preventDefault();
    if (e.isComposing || e.keyCode === 229) { pending = true; return; }
    fire();
  });
  input.addEventListener("compositionend", () => {
    if (pending) { pending = false; setTimeout(fire, 0); }
  });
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
    this.previewKey = null;   // ffmpeg pid the WebRTC readers belong to

    this.stateEl = el("span", { class: "state" }, "-");
    this.nameEl = el("span", { class: "name" });
    this.timeEl = el("span", { class: "rectime" }, "--:--:--");
    this.srcEl = el("span", { class: "srcbadge" });
    this.devEl = el("span", { class: "devname" });
    // watchdog restarts of the recording (cumulative). Click = acknowledge -> counter 0, blinking stops
    this.wdEl = el("button", { class: "wdbadge", onclick: () => this.ackWatchdog() });
    this.video = el("video", { muted: true, autoplay: true, playsinline: true });
    this.video.muted = true;
    this.ovl = el("div", { class: "ovl" }, "입력 확인 꺼짐");
    this.badge = el("span", { class: "badge" });
    this.meters = el("canvas", { class: "meters" });
    this.fileEl = marquee("file");      // long names (long tag) scroll like the target path
    this.targetEl = marquee("target");
    this.statsEl = el("div", { class: "stats" });
    this.xferEl = el("div");
    this.reasonEl = el("div", { class: "reason" });

    // File name tag ({tag} token). Applies from the next recording/file the channel starts.
    this.tagInput = el("input", { type: "text", class: "grow", placeholder: "파일명 태그 (예: 12시 뉴스)", maxlength: 50 });
    this.tagBtn = el("button", { class: "small", onclick: () => this.applyTag() }, "태그 적용");
    // "?" help instead of a text note, so the tag input gets the width: hover or click shows it
    this.tagTip = el("span", { class: "tip" });
    this.tagNote = el("button", { type: "button", class: "help", "aria-label": "태그 도움말",
      onclick: e => { e.stopPropagation(); this.tagNote.classList.toggle("open"); } }, "?", this.tagTip);
    this.tagInput.addEventListener("input", () => this.markTagDirty());
    onEnter(this.tagInput, () => this.applyTag());
    this.tagInput.addEventListener("keydown", e => {
      if (e.key === "Escape") { this.tagInput.value = this.snap.tag || ""; this.markTagDirty(); this.tagInput.blur(); }
    });

    this.recBtn = el("button", { class: "rec bigbtn", onclick: () => this.act("rec_start") }, "● REC");
    this.stopBtn = el("button", { class: "bigbtn", onclick: () => this.stop() }, "■ STOP");
    this.monChk = this.check("입력확인", v => this.act(v ? "monitor_on" : "monitor_off"));
    this.testChk = this.check("TEST", v => this.act(v ? "test_on" : "test_off"));
    this.xferChk = this.check("전송", v => this.act(v ? "transfer_on" : "transfer_off"));

    this.node = el("div", { class: "card" },
      el("div", { class: "hd" }, this.stateEl, this.nameEl, el("span", { class: "id" }, `#${snap.id}`), this.devEl, this.wdEl, this.timeEl),
      el("div", { class: "media" }, el("div", { class: "vid" }, this.video, this.ovl, this.badge),
        el("div", { class: "mwrap" }, this.meters)),
      el("div", { class: "info" }, this.fileEl,
        el("div", { class: "trow" }, el("span", { class: "tlbl" }, "TARGET"), this.targetEl), this.statsEl, this.xferEl),
      el("div", { class: "tagrow" }, this.tagInput, this.tagBtn, this.tagNote),
      this.reasonEl,
      el("div", { class: "ctrl" }, this.recBtn, this.stopBtn, this.monChk.label, this.testChk.label,
        this.xferChk.label, el("span", { class: "grow" }),
        el("button", { class: "small", onclick: () => openLog(this.id, this.snap) }, "로그"), this.srcEl));
  }

  check(text, fn) {
    const input = el("input", { type: "checkbox" });
    input.addEventListener("change", () => fn(input.checked));
    const span = el("span", {}, text);
    const label = el("label", { class: "chk" }, input, span);
    return { input, label, text: span };
  }

  async act(action, value) {
    try { return await api("POST", `/api/v1/channels/${this.id}/${action}`, value === undefined ? undefined : { value }); }
    catch (e) { toast(`${this.snap.name}: ${e.message}`, true); return null; }
  }

  markTagDirty() {
    const dirty = this.tagInput.value.trim() !== (this.snap.tag || "");
    this.tagInput.classList.toggle("dirty", dirty);
    this.tagBtn.classList.toggle("primary", dirty);
  }

  async applyTag() {
    const typed = this.tagInput.value.trim();
    const r = await this.act("set_tag", typed);
    if (!r) return;
    // the server makes the tag file-name safe: show what is actually stored
    const v = typeof r.value === "string" ? r.value : typed;
    this.tagInput.value = v; this.markTagDirty();
    const fixed = v !== typed ? ` (특수문자 → '_')` : "";
    toast(`${this.snap.name}: 태그 ${v ? `'${v}'` : "삭제"}${fixed}${this.snap.record ? " — 다음 녹화부터 적용" : ""}`);
    this.tagInput.blur();
  }

  stop() { this.act("rec_stop"); }

  ackWatchdog() {
    const s = this.snap, w = s.wd_last || {};
    const when = w.time ? new Date(w.time * 1000).toLocaleString() : "-";
    modal(`${s.name}: 워치독 재시작 ${s.wd_restarts}회`, el("div", { style: "display:grid;gap:6px" },
      el("div", {}, `마지막 재시작: ${when}`), el("div", { class: "muted" }, `사유: ${w.reason || "-"}`),
      el("div", { class: "muted" }, "재시작 지점에서 녹화 파일이 나뉘었을 수 있습니다. 확인 후 경고를 해제하세요."),
      el("div", { class: "muted" }, "자세한 내용은 카드의 로그 버튼에서 확인할 수 있습니다.")), [
      { label: "닫기" },
      { label: "확인 (경고 해제)", cls: "primary", action: () => this.act("wd_reset") }]);
  }

  update(s) {
    this.snap = s;
    this.node.className = `card ${s.state}${s.wd_restarts ? " wdwarn" : ""}`;
    this.wdEl.style.display = s.wd_restarts ? "" : "none";
    this.wdEl.textContent = `⚠ 재시작 ${s.wd_restarts || 0}`;
    this.wdEl.title = s.wd_restarts ? `워치독이 녹화를 ${s.wd_restarts}회 재시작했습니다`
      + (s.wd_last ? `\n마지막: ${new Date(s.wd_last.time * 1000).toLocaleString()} — ${s.wd_last.reason}` : "")
      + "\n클릭: 확인 후 경고 해제" : "";
    this.stateEl.className = `state ${s.state}`;
    this.stateEl.textContent = { RECORDING: "REC", MONITOR: "MON", STOPPED: "STOP", STARTING: "START",
      STOPPING: "STOPPING", RETRY: "RETRY", ERROR: "ERROR" }[s.state] || s.state;
    this.nameEl.textContent = s.name;
    this.devEl.textContent = s.device || "장치 미지정";
    this.devEl.title = `DeckLink 입력: ${s.device || "-"}${s.test ? " (현재 TEST 신호 사용 중)" : ""}`;
    this.devEl.classList.toggle("test", !!s.test);
    const rec = s.rec_started && s.record;
    const sched = s.record && s.owner && s.owner.startsWith("sched:")
      ? (SCHEDULES.find(x => `sched:${x.id}` === s.owner) || {}) : null;
    this.srcEl.style.display = s.record ? "" : "none";
    this.srcEl.className = "srcbadge" + (sched ? "" : " manual");
    this.srcEl.textContent = sched ? `예약${sched.title ? ": " + sched.title : ""}` : "수동";
    this.srcEl.title = this.srcEl.textContent;
    this.timeEl.textContent = rec ? fmt.dur(s.rec_elapsed) : "--:--:--";
    this.timeEl.className = "rectime" + (rec ? " on" : "");
    this.badge.textContent = `${s.codec_label}${s.test ? " · TEST" : ""}${s.preview.vcodec === "h264_nvenc" ? " · NVENC" : ""}`;
    this.recBtn.classList.toggle("on", s.record);
    this.recBtn.disabled = s.record;
    this.stopBtn.disabled = !s.record;
    this.monChk.input.checked = s.monitor;
    this.testChk.input.checked = s.test;
    this.xferChk.input.checked = s.transfer && s.transfer_allowed;
    // during a recording transfer can be switched on (rate-limited catch-up) but not off
    const xferLocked = s.record && s.transfer;
    this.xferChk.input.disabled = !s.transfer_allowed || xferLocked;
    this.xferChk.label.classList.toggle("disabled", !s.transfer_allowed);
    // locked ON: the checkbox can't be clicked, but it must read clearly as "transfer is ON"
    this.xferChk.label.classList.toggle("lockon", s.transfer_allowed && xferLocked);
    this.xferChk.text.textContent = s.transfer_allowed && xferLocked ? "전송 ON 🔒" : "전송";
    this.xferChk.label.title = !s.transfer_allowed ? "이 코덱은 전송 불가"
      : `→ ${s.target_path || "(target 미지정)"}` + (xferLocked ? "\n녹화 중에는 전송을 끌 수 없습니다 (녹화 정지 후 변경)"
        : s.record ? "\n녹화 중에 켜면 이미 녹화된 부분은 속도 제한을 걸고 전송" : "");

    mqSet(this.targetEl, s.target_path || "(target 미지정)",
      `전송 경로 (target): ${s.target_path || "미지정"}` + (!s.transfer_allowed ? "\n이 코덱은 전송 불가" : s.transfer ? "\n전송 ON" : "\n전송 OFF"));
    this.targetEl.classList.toggle("off", !(s.transfer && s.transfer_allowed));
    this.targetEl.classList.toggle("none", !s.target_path);
    const f = s.current_file ? s.current_file.split("/").pop() : (s.files[0] ? s.files[0].path.split("/").pop() : "");
    mqSet(this.fileEl, f ? (s.current_file ? "● " : "") + f : "-", s.current_file || "");
    this.fileEl.classList.toggle("live", !!s.current_file);
    const p = s.progress || {};
    if (s.mode) {
      // real-time speed measured by the server over the last 5 s (ffmpeg's speed= is a run average)
      const slow = s.slow_for !== null && s.slow_for !== undefined;
      const sp = s.rt_speed !== null && s.rt_speed !== undefined ? `${s.rt_speed.toFixed(2)}x` : (p.speed || "-");
      this.statsEl.replaceChildren(
        `fps ${p.fps ?? "-"} · drop ${p.drop ?? 0} · dup ${p.dup ?? 0} · `,
        el("span", { class: slow ? "slow" : "", title: "최근 5초 실측 인코딩 속도 (1.00x = 실시간)" },
          `speed ${sp}${slow ? ` (느림 ${Math.round(s.slow_for)}s)` : ""}`),
        ` · ${s.segment_enabled ? `seg ${s.segment_minutes}m` : "no seg"}`,
        s.restarts ? el("span", { class: "restarts", title: "연속 재시작 횟수 / 다음 재시작 대기" },
          ` · restart ${s.restarts} (다음 대기 ${Math.round(s.next_hold)}s)`) : "");
    } else this.statsEl.textContent = s.device || "장치 미지정";

    this.xferEl.innerHTML = "";
    const xs = s.transfer_status;
    if (xs && xs.jobs && xs.jobs.length) {
      const j = xs.jobs[xs.jobs.length - 1];
      this.xferEl.append(el("div", { class: "row muted" },
        el("span", { title: xs.method === "bmx" ? "bmxtranswrap 재포장 전송: % 는 원본 대비 출력 크기 (근사치)" : "binary copy 전송" },
          `전송${xs.method === "bmx" ? " (bmx)" : ""} ${j.state} ${j.pct}% ${j.rate_mbps ? j.rate_mbps + " Mbps" : ""}`),
        j.limit_mbps && j.state !== "done" ? el("span", { class: "xfer-lim", title: "녹화 중에 켠 전송: 속도 제한 (설정 > 녹화)" },
          `제한 ${j.limit_mbps} Mbps`) : null,
        j.error ? el("span", { style: "color:#ff6b6b" }, j.error) : null),
        // light sweep while the transfer is running (waiting for data / copying / finalizing)
        xferBar(j.pct, ["waiting", "copying", "finalizing"].includes(j.state)));
    }
    const ps = s.proxy_status;
    if (s.proxy_allowed && (s.proxy || (ps && ps.active)) && ps && ps.jobs.length) {
      const j = ps.jobs[ps.jobs.length - 1];
      const run = ["waiting", "encoding", "finalizing"].includes(j.state);
      const st = { waiting: "대기", encoding: "인코딩", finalizing: "마무리", done: "완료", error: "오류", stopped: "중단" }[j.state] || j.state;
      this.xferEl.append(el("div", { class: "row muted", title: `프록시 → ${j.dir}\n인코더 ${j.encoder || "-"}${j.speed ? ` · speed ${j.speed}` : ""}` },
        el("span", { class: "proxy-tag" + (j.state === "error" ? " bad" : run ? " on" : "") }, "PROXY"),
        `${st} ${fmt.dur(j.out_sec)} · 이미지 ${j.images}장`,
        j.limit_mbps && run ? el("span", { class: "xfer-lim", title: "녹화 중에 켠 프록시: 이미 녹화된 부분을 제한 속도로 따라잡는 중" }, `따라잡기 ${j.limit_mbps} Mbps`) : null,
        j.error ? el("span", { style: "color:#ff6b6b" }, j.error) : null));
    } else if (s.proxy && s.proxy_allowed && s.record) {
      this.xferEl.append(el("div", { class: "row muted" }, el("span", { class: "proxy-tag" }, "PROXY"), "켜짐 (녹화 파일 대기)"));
    }
    this.reasonEl.textContent = [s.reason, s.pending].filter(Boolean).join(" · ");
    // never overwrite what the operator is typing
    if (document.activeElement !== this.tagInput && !this.tagInput.classList.contains("dirty")) this.tagInput.value = s.tag || "";
    if (document.activeElement !== this.tagInput) this.markTagDirty();
    const diff = s.record && s.session_tag && s.session_tag !== s.tag;
    this.tagTip.textContent = "변경은 다음 녹화부터" + (diff ? `\n현재 녹화: '${s.session_tag}'` : "") +
      "\n\n사용 가능: 한글·영문·숫자·공백 - _ . ( )\n그 밖의 특수문자는 '_' 로 바뀝니다";
    this.tagNote.classList.toggle("warn", !!diff);
    // A new ffmpeg (monitor <-> record, auto restart) is a new stream: the old WebRTC session
    // would only notice via ICE timeout (~20 s frozen frame), so reconnect as soon as the pid
    // changes and the new process delivers frames.
    const live = s.preview.active && (s.state === "MONITOR" || s.state === "RECORDING");
    this.ovl.textContent = live ? "" : s.state === "STARTING" || s.state === "STOPPING" ? "전환 중…"
      : s.mode ? "프리뷰 없음 (MediaMTX)" : s.state === "RETRY" ? "재시도 대기" : "입력 확인 꺼짐";
    this.setPreview(live ? String(s.pid) : null, s.preview.paths);
  }

  // ---------------- WebRTC preview
  setPreview(key, paths) {
    if (key === this.previewKey) return;
    this.previewKey = key;
    this.closeReaders();
    if (!key) return;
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
  renderTakeButton(list);
  renderMonAll(list);
  const recN = list.filter(s => s.state === "RECORDING").length;
  document.getElementById("chCount").textContent = `${list.length}채널${recN ? ` · 녹화 ${recN}` : ""}`;
}

// 입력확인 ALL: checked = every channel on, unchecked = all off, indeterminate = mixed
// (each card can still switch its own channel). Right after a click the wanted value is kept
// until the channels report it (or 4 s), so the box does not flicker back.
let MON_ALL_PENDING = null;
function renderMonAll(list) {
  const box = document.getElementById("monAll");
  const onN = list.filter(s => s.monitor).length;
  const p = MON_ALL_PENDING;
  if (p && (Date.now() - p.t > 4000 || onN === (p.want ? list.length : 0))) MON_ALL_PENDING = null;
  if (MON_ALL_PENDING) { box.checked = p.want; box.indeterminate = false; box.parentElement.classList.toggle("on", p.want); return; }
  box.checked = list.length > 0 && onN === list.length;
  box.indeterminate = onN > 0 && onN < list.length;
  box.parentElement.classList.toggle("on", box.checked);
}

// RESET TAKE button shows the take number: one value when all channels agree, else min-max
function renderTakeButton(list) {
  const btn = document.getElementById("takeReset");
  const on = list.filter(s => s.take);
  if (!on.length) { btn.innerHTML = "RESET<br>TAKE"; btn.classList.remove("hold");
    btn.title = "take 번호 꺼짐 (설정 → Take 번호)"; return; }
  const takes = on.map(s => s.take), lo = Math.min(...takes), hi = Math.max(...takes);
  btn.innerHTML = `RESET<br>TAKE [${lo === hi ? lo : `${lo}-${hi}`}]`;
  const hold = on.some(s => s.take_hold);
  btn.classList.toggle("hold", hold);
  btn.title = on.map(s => `#${s.id} ${s.name || ""}: [${s.take}]${s.take_hold ? " (리셋됨 · 다음 녹화부터 [1])" : s.record ? " 녹화 중" : " 다음 녹화"}`).join("\n") +
    "\n\n클릭: 모든 채널 take 번호를 1 로 (녹화 중인 채널은 다음 녹화부터) · STOP 할 때마다 1 씩 증가";
}

// ------------------------------------------------------------------ log
const logBox = () => document.getElementById("log");
let LOG_FOLLOW = lsGet("log.follow", true);

function setFollow(v) {
  LOG_FOLLOW = v; lsSet("log.follow", v);
  const b = document.getElementById("logFollow");
  b.classList.toggle("primary", v);
  b.textContent = v ? "FOLLOW ON" : "FOLLOW OFF";
  if (v) logBox().scrollTop = logBox().scrollHeight;
}

async function copyLogs() {
  const text = [...logBox().children].map(d => d.textContent).join("\n");
  try { await copyText(text); toast(`로그 ${logBox().children.length}줄 복사됨`); }
  catch (e) { toast(`복사 실패: ${e.message}`, true); }
}

function appendLogs(entries) {
  const box = logBox();
  const atBottom = LOG_FOLLOW;
  for (const e of entries) {
    const cls = e.msg.includes("[AUTO-RESTART]") ? "ar" : e.level;
    box.append(el("div", { class: cls }, `${e.time} ${e.level.padEnd(7)} ${e.src}: ${e.msg}`));
  }
  while (box.children.length > 600) box.firstChild.remove();
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function openLog(id, snap) {
  const pre = el("pre", { class: "log", style: "max-height:60vh" }, "loading…");
  const m = modal(`ffmpeg 로그 — ${snap.name}`, pre, [
    { label: "📋 복사", action: async () => {
      try { await copyText(pre.textContent); toast(`로그 ${pre.textContent.split("\n").length}줄 복사됨`); }
      catch (e) { toast(`복사 실패: ${e.message}`, true); }
      return true;   // keep the window open
    } },
    { label: "닫기" }]);
  try {
    const r = await api("GET", `/api/v1/channels/${id}/ffmpeg-log?lines=300`);
    pre.textContent = (r.cmd ? "$ " + r.cmd + "\n\n" : "") + (r.lines.join("\n") || "(실행 중인 ffmpeg 없음)");
  } catch (e) { pre.textContent = e.message; }
  return m;
}

document.addEventListener("click", () => document.querySelectorAll(".help.open").forEach(h => h.classList.remove("open")));

// ------------------------------------------------------------------ scheduler card
const DAYS = ["월", "화", "수", "목", "금", "토", "일"];
const SCHED_STATUS = { active: "진행중", upcoming: "예약됨", completed: "완료", disabled: "중지됨" };
let SCHEDULES = [];
const SCHED = { sort: lsGet("sched.sort", { col: "start", dir: 1 }) };

function nowDefaults() {
  const p = n => String(n).padStart(2, "0"), d = new Date();
  const a = new Date(d.getTime() + 60e3), b = new Date(d.getTime() + 120e3);
  return { start: `${p(a.getHours())}:${p(a.getMinutes())}`, end: `${p(b.getHours())}:${p(b.getMinutes())}`,
    date: `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}` };
}

function buildSchedulerCard() {
  const def = nowDefaults();
  const f = SCHED.f = {
    ch: el("select"),
    title: el("input", { type: "text", placeholder: "타이틀 (녹화 파일명 태그)", style: "width:260px" }),
    transfer: el("input", { type: "checkbox" }),
    start: el("input", { type: "time", value: def.start }),
    end: el("input", { type: "time", value: def.end }),
    date: el("input", { type: "date", value: def.date }),
    stopOnly: el("input", { type: "checkbox" }),
    days: DAYS.map((d, i) => el("input", { type: "checkbox", value: i })),
  };
  // focusing a time/date field refreshes only that field to "now"-based defaults (stale page)
  for (const k of ["start", "end", "date"]) f[k].addEventListener("focus", () => {
    if (!f[k].dataset.touched) f[k].value = nowDefaults()[k];
  });
  for (const k of ["start", "end", "date"]) f[k].addEventListener("change", () => { f[k].dataset.touched = "1"; });
  const syncStopOnly = () => { for (const k of ["start", "title", "transfer"]) f[k].disabled = f.stopOnly.checked; };
  f.stopOnly.addEventListener("change", syncStopOnly);

  SCHED.tbody = el("tbody");
  const cols = [["ch", "채널"], ["title", "타이틀"], ["start", "시작"], ["end", "종료"], ["repeat", "반복/날짜"],
    ["transfer", "전송"], ["status", "상태"]];
  SCHED.head = el("tr", {}, ...cols.map(([k, label]) => el("th", { "data-col": k, onclick: () => {
    SCHED.sort = { col: k, dir: SCHED.sort.col === k ? -SCHED.sort.dir : 1 }; lsSet("sched.sort", SCHED.sort); renderSchedules();
  } }, label)), el("th", {}, "동작"));

  document.getElementById("schedBody").replaceChildren(
    el("div", { class: "sched-form" },
      f.ch, f.title, el("label", { class: "chk" }, f.transfer, "전송"),
      el("span", { class: "lbl" }, "시작"), f.start, el("span", { class: "lbl" }, "종료"), f.end,
      el("span", { class: "lbl" }, "날짜(1회)"), f.date,
      el("label", { class: "chk stoponly" }, f.stopOnly, "정지 전용 (수동 녹화도 종료 시각에 정지)"),
      el("button", { class: "primary", onclick: addSchedule }, "예약 추가"),
      el("div", { class: "days" }, el("span", { class: "lbl" }, "반복 요일 (선택하면 매주 반복, 날짜 무시)"),
        ...f.days.map((c, i) => el("label", { class: "chk" }, c, DAYS[i])))),
    el("div", { class: "row", style: "margin-top:8px" }, el("span", { class: "grow" }),
      el("button", { class: "small", onclick: deleteCompleted }, "완료된 예약 모두 삭제")),
    el("div", { class: "sched-wrap" }, el("table", { class: "sched" }, el("thead", {}, SCHED.head), SCHED.tbody)));
}

function fillChannelSelect(list) {
  const sel = SCHED.f && SCHED.f.ch;
  if (!sel) return;
  const sig = list.map(c => `${c.id}:${c.name}`).join(",");
  if (sel.dataset.sig === sig) return;
  const cur = sel.value;
  sel.replaceChildren(...list.map(c => el("option", { value: c.id }, `${c.name} (#${c.id})`)));
  if (cur && list.some(c => String(c.id) === cur)) sel.value = cur;
  sel.dataset.sig = sig;
  renderSchedules();
}

function chName(id) { const c = S.cards[id]; return c ? c.snap.name : `#${id}`; }

function renderSchedules() {
  if (!SCHED.tbody) return;
  const key = {
    ch: e => chName(e.channel), title: e => e.title, start: e => e.stop_only ? "" : e.start, end: e => e.end,
    repeat: e => e.days.length ? "0" + e.days.join("") : e.date, transfer: e => String(e.transfer),
    status: e => ["active", "upcoming", "disabled", "completed"].indexOf(e.status),
  }[SCHED.sort.col] || (e => e.start);
  const list = [...SCHEDULES].sort((a, b) => (key(a) > key(b) ? 1 : key(a) < key(b) ? -1 : 0) * SCHED.sort.dir);
  for (const th of SCHED.head.children) {
    const c = th.dataset.col;
    if (c) th.textContent = th.textContent.replace(/ [▲▼]$/, "") + (c === SCHED.sort.col ? (SCHED.sort.dir > 0 ? " ▲" : " ▼") : "");
  }
  const act = (label, fn, cls) => el("button", { class: "small " + (cls || ""), onclick: async () => {
    try { await fn(); } catch (e) { toast(e.message, true); }
  } }, label);
  SCHED.tbody.replaceChildren(...list.map(e => el("tr", { class: e.status },
    el("td", {}, chName(e.channel)),
    el("td", { class: "title" }, e.stop_only ? "[정지 전용]" : (e.title || "-")),
    el("td", { class: "mono" }, e.stop_only ? "-" : e.start),
    el("td", { class: "mono" }, e.end),
    el("td", {}, e.days.length ? "매주 " + e.days.map(d => DAYS[d]).join("") : e.date),
    el("td", {}, e.stop_only ? "-" : e.transfer ? "O" : "-"),
    el("td", { class: `st-${e.status}` }, SCHED_STATUS[e.status] || e.status),
    el("td", {},
      act(e.enabled ? "중지" : "재개", () => {
        if (e.enabled && e.status === "active" && !confirm("진행 중인 예약입니다. 중지하면 이 예약이 시작한 녹화도 정지됩니다. 계속할까요?")) return;
        return api("PATCH", `/api/v1/schedules/${e.id}`, { enabled: !e.enabled });
      }), " ",
      act("+10분", () => api("POST", `/api/v1/schedules/${e.id}/extend`)), " ",
      act("삭제", () => confirm(e.status === "active" ? "진행 중인 예약입니다. 삭제하면 이 예약이 시작한 녹화도 정지됩니다. 삭제할까요?"
        : "이 예약을 삭제할까요?") && api("DELETE", `/api/v1/schedules/${e.id}`), "danger")))));
  if (!list.length) SCHED.tbody.append(el("tr", {}, el("td", { colspan: 8, class: "muted" }, "등록된 예약이 없습니다.")));
}

async function addSchedule() {
  const f = SCHED.f;
  const days = f.days.filter(c => c.checked).map(c => Number(c.value));
  const body = { channel: Number(f.ch.value), title: f.title.value.trim(), transfer: f.transfer.checked,
    start: f.start.value, end: f.end.value, date: days.length ? "" : f.date.value, days, stop_only: f.stopOnly.checked };
  if (!body.channel) return toast("채널을 선택하세요", true);
  if (!body.end || (!body.stop_only && !body.start)) return toast("시작/종료 시각을 입력하세요", true);
  if (!days.length && !body.date) return toast("반복 요일을 선택하거나 1회성 날짜를 지정하세요", true);
  try {
    await api("POST", "/api/v1/schedules", body);
    toast(`예약 추가: ${chName(body.channel)} ${body.stop_only ? "정지 " + body.end : body.start + "–" + body.end}`);
    // keep channel/times/days for the next similar entry, clear only title + stop-only (as before)
    f.title.value = ""; f.stopOnly.checked = false; f.stopOnly.dispatchEvent(new Event("change"));
  } catch (e) { toast(e.message, true); }
}

async function deleteCompleted() {
  const n = SCHEDULES.filter(e => e.status === "completed").length;
  if (!n) return toast("완료된 예약이 없습니다.");
  if (!confirm(`완료된 예약 ${n}건을 모두 삭제할까요?`)) return;
  try { const r = await api("POST", "/api/v1/schedules/delete_completed"); toast(`${r.deleted_count}건 삭제됨`); }
  catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ boot
async function boot() {
  clockTick(document.getElementById("clock"));
  try {
    S.info = await api("GET", "/api/v1/info");
    S.whepPort = S.info.mediamtx.whep_port;
    renderHostBadge(document.getElementById("hostname"), S.info);
    document.getElementById("build").replaceChildren(buildBadge(S.info.build, "build"));
    document.title = `${S.info.name} — SVCR`;
  } catch { /* server down */ }
  const sys = window.__sys = new SysPanel(document.getElementById("sysBody"));
  await sys.loadHistory();
  const modeBtn = document.getElementById("sysMode");
  modeBtn.textContent = `표시: ${sys.mode}`;
  modeBtn.onclick = () => { modeBtn.textContent = `표시: ${sys.cycleMode()}`; };
  const winBtn = document.getElementById("sysWin");
  winBtn.textContent = `범위: ${sys.windowLabel()}`;
  winBtn.onclick = () => { winBtn.textContent = `범위: ${sys.cycleWindow()}`; };
  buildSchedulerCard();
  const collapse = (btnId, panelId, key) => {
    const p = document.getElementById(panelId), b = document.getElementById(btnId);
    const set = v => { p.classList.toggle("collapsed", v); b.textContent = v ? "펼치기" : "접기"; lsSet(key, v); };
    set(lsGet(key, false));
    b.onclick = () => set(!p.classList.contains("collapsed"));
  };
  collapse("sysToggle", "sysPanel", "ui.sysCollapsed");
  collapse("logToggle", "logPanel", "ui.logCollapsed");
  document.getElementById("logFollow").onclick = () => setFollow(!LOG_FOLLOW);
  document.getElementById("logCopy").onclick = copyLogs;
  document.getElementById("logClear").onclick = () => { logBox().replaceChildren(); };
  setFollow(LOG_FOLLOW);
  collapse("schedToggle", "schedPanel", "ui.schedCollapsed");
  collapse("filesToggle", "filesPanel", "ui.filesCollapsed");
  buildFileExplorer();
  fxInit();
  fxAutoRefresh(document.getElementById("filesPanel"));

  const batch = async (action, confirmMsg) => {
    if (confirmMsg && !confirm(confirmMsg)) return;
    try { await api("POST", "/api/v1/batch", { channels: "all", action }); } catch (e) { toast(e.message, true); }
  };
  document.getElementById("recAll").onclick = () => batch("rec_start");
  document.getElementById("stopAll").onclick = () => batch("rec_stop");
  document.getElementById("monAll").onchange = e => {
    const want = e.target.checked;
    MON_ALL_PENDING = { want, t: Date.now() };
    batch(want ? "monitor_on" : "monitor_off");
  };
  // batch tag: whatever is in channel #1's tag box (typed, applied or not) goes to every channel
  const applyTagAll = async () => {
    const cards = Object.values(S.cards).sort((a, b) => a.id - b.id);
    const src = S.cards[1] || cards[0];
    if (!src) return toast("채널이 없습니다", true);
    const typed = src.tagInput.value.trim();
    try {
      const r = await api("POST", "/api/v1/batch", { channels: "all", action: "set_tag", value: typed });
      const n = r.results.filter(x => x.ok).length;
      const got = r.results.find(x => x.ok && typeof x.value === "string");
      const v = got ? got.value : typed;        // file-name-safe tag as stored by the server
      const recN = cards.filter(c => c.snap && c.snap.record).length;
      toast(`#${src.id} 태그 → ${n}개 채널: ${v ? `'${v}'` : "삭제"}${v !== typed ? " (특수문자 → '_')" : ""}${recN ? ` — 녹화 중인 ${recN}개 채널은 다음 녹화부터` : ""}`);
      for (const c of cards) { c.tagInput.value = v; c.tagInput.classList.remove("dirty"); c.markTagDirty(); }
    } catch (e) { toast(e.message, true); }
  };
  document.getElementById("tagAllBtn").onclick = applyTagAll;
  document.getElementById("takeReset").onclick = async () => {
    try { await api("POST", "/api/v1/batch", { channels: "all", action: "take_reset" });
      toast("모든 채널 take 번호 → 1 (녹화 중인 채널은 다음 녹화부터)"); }
    catch (e) { toast(e.message, true); }
  };

  const pills = document.getElementById("pills");
  subscribe(["channels", "sysinfo", "log", "schedules", "filecopy"], {
    channels: list => { renderChannels(list); fillChannelSelect(list); },
    sysinfo: s => {
      sys.update(s);
      document.getElementById("schedClock").textContent = "서버 " + new Date(s.t * 1000).toLocaleString("sv-SE").slice(0, 19);
    },
    log: appendLogs,
    schedules: l => { SCHEDULES = l; renderSchedules(); },
    filecopy: fxJobs,
  }, ok => {
    pills.innerHTML = "";
    pills.append(el("span", { class: "pill " + (ok ? "ok" : "bad") }, ok ? "서버 연결" : "서버 끊김"));
    if (S.info) {
      pills.append(...[el("span", { class: "pill " + (S.info.mediamtx.reachable ? "ok" : "bad") }, "MediaMTX"),
        el("span", { class: "pill " + (S.info.nvenc.available ? "ok" : "warn") }, S.info.nvenc.available ? "NVENC" : "x264"),
        S.info.ntp_start && S.info.ntp_start.enabled ? el("span", {
          class: "pill " + (S.info.ntp_start.warning ? "warn" : "ok"),
          title: S.info.ntp_start.warning || `REC 시 지금 + ${S.info.ntp_start.lead_sec}s 를 ${S.info.ntp_start.align_sec}s 단위로 올린 NTP 시각의 프레임부터 녹화` },
          `NTP 시작${S.info.ntp_start.warning ? " ⚠" : ""}`) : null,
        el("span", { class: "pill" + (S.info.transfer_warning ? " bad" : ""), title: S.info.transfer_warning || "" },
          `전송: ${{ copy: "binary copy", bmx: "bmx" }[S.info.transfer_method] || S.info.transfer_method}`
          + (S.info.transfer_warning ? ` ⚠ → ${{ copy: "binary copy" }[S.info.transfer_effective] || S.info.transfer_effective}` : ""))].filter(Boolean));
    }
  });
  try { SCHEDULES = await api("GET", "/api/v1/schedules"); renderSchedules(); } catch { /* ignore */ }
  requestAnimationFrame(meterLoop);
}
boot();
