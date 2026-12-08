"use strict";
// Settings editor: edits a copy of config.json and PUTs the whole document on save.

let CFG = null, META = null, DEVICES = [], LIVE = {}, DIRTY = false;

const setDirty = v => { DIRTY = v; document.getElementById("dirty").style.display = v ? "" : "none"; };
window.addEventListener("beforeunload", e => { if (DIRTY) { e.preventDefault(); e.returnValue = ""; } });

// generic bound inputs ------------------------------------------------------
function bind(obj, key, type, opts = {}) {
  let input;
  if (type === "bool") {
    input = el("input", { type: "checkbox" });
    input.checked = !!obj[key];
    input.addEventListener("change", () => { obj[key] = input.checked; setDirty(true); opts.onchange && opts.onchange(); });
    return input;
  }
  if (type === "select") {
    input = el("select", {}, ...opts.options.map(o => el("option", { value: o.value }, o.label)));
    input.value = obj[key] ?? "";
  } else {
    input = el("input", { type: type === "number" ? "number" : "text", step: opts.step || "any" });
    input.value = obj[key] ?? "";
  }
  input.addEventListener("input", () => {
    obj[key] = type === "number" ? (input.value === "" ? "" : Number(input.value)) : input.value;
    setDirty(true); opts.onchange && opts.onchange();
  });
  if (opts.placeholder) input.placeholder = opts.placeholder;
  return input;
}

// one setting = one row: key cell (name + "?" help balloon) | value cell
function field(label, input, help) {
  return el("div", { class: "kv" },
    el("div", { class: "k" }, el("span", {}, label), help ? helpTip(help) : null),
    el("div", { class: "v" }, input));
}

// DeckLink input formats of the channel's device, cached per device name
const FORMATS = {};
async function deviceFormats(device) {
  if (!device) throw new Error("DeckLink 입력을 먼저 선택하세요");
  if (!FORMATS[device]) FORMATS[device] = api("GET", `/api/v1/devices/decklink/formats?device=${encodeURIComponent(device)}`)
    .catch(e => { delete FORMATS[device]; throw e; });
  return FORMATS[device];
}

function formatField(ch) {
  const listId = `fmts_${ch.id}_${Math.random().toString(36).slice(2, 7)}`;
  const dl = el("datalist", { id: listId });
  const input = bind(ch, "format_code", "text");
  input.setAttribute("list", listId);
  input.addEventListener("focus", async () => {
    try {
      const f = await deviceFormats(ch.device);
      dl.replaceChildren(...f.map(x => el("option", { value: x.code }, x.description)));
    } catch { /* tooltip shows the error */ }
  });
  const tip = async () => {
    const f = await deviceFormats(ch.device);
    return el("div", {},
      el("div", {}, el("b", {}, ch.device), ` 가 지원하는 입력 포맷 ${f.length}개 (format_code — 설명)`),
      el("table", {}, ...f.map(x => el("tr", { class: x.code === ch.format_code ? "cur" : "" },
        el("td", {}, x.code), el("td", {}, x.description)))),
      el("div", { style: "margin-top:6px" }, "입력칸에 코드를 직접 쓰거나 목록에서 고르세요. 1080i59.94 = Hi59"));
  };
  return field("입력 포맷 (format_code)", el("span", { style: "display:contents" }, input, dl), tip);
}

function pathInput(obj, key, onchange) {
  const inp = bind(obj, key, "text", { onchange });
  return el("div", { class: "pathin" }, inp, el("button", { class: "small", type: "button", onclick: e => {
    e.preventDefault();
    pickDir(obj[key] || "/", p => { obj[key] = p; inp.value = p; setDirty(true); onchange && onchange(); });
  } }, "찾기"));
}

// filename preview (mirrors svcr/ffcmd.py render_basename) -----------------
function exampleName(ch) {
  const t = CFG.recording.filename_template || "";
  const now = new Date(), p2 = n => String(n).padStart(2, "0");
  const codec = META.codecs.find(c => c.id === ch.codec);
  const v = { prefix: ch.prefix ? ch.prefix + "_" : "", tag: "", name: ch.name, id: ch.id, host: CFG.server.name,
    codec: ch.codec, date: `${now.getFullYear()}${p2(now.getMonth() + 1)}${p2(now.getDate())}`,
    time: `${p2(now.getHours())}${p2(now.getMinutes())}${p2(now.getSeconds())}`,
    take: CFG.recording.take_enabled !== false ? "[1]" : "" };
  if (v.take && !t.includes("{take}")) v.tag = v.take + "_";
  let out = t;
  for (const [k, val] of Object.entries(v)) out = out.split(`{${k}}`).join(val);
  return `${out}.${codec ? codec.ext : "?"}`;
}

// channels --------------------------------------------------------------------
function channelEditor(ch) {
  const live = LIVE[ch.id];
  const recording = live && live.record;
  const box = el("div", { class: "chan-ed" + (ch.enabled ? "" : " disabled") });
  const example = el("span", { class: "mono muted" });
  const codecInfo = () => META.codecs.find(c => c.id === ch.codec) || {};
  const proresRow = el("span");
  const fragRow = el("span");
  const proxyRow = el("span");
  const proxyNote = el("span", { class: "muted mono" });
  const xferNote = el("span");
  const refresh = () => {
    example.textContent = exampleName(ch);
    proresRow.style.display = codecInfo().prores ? "" : "none";
    fragRow.style.display = codecInfo().fragmentable ? "" : "none";
    proxyRow.style.display = codecInfo().ext === "mxf" ? "" : "none";
    const root = (CFG.proxy || {}).path || ch.target_path;
    proxyNote.textContent = !ch.proxy ? "" : root ? `→ ${root}/${exampleName(ch).replace(/\.mxf$/, "")}/` : "⚠ 전송 경로(target_path) 또는 프록시 저장 경로가 필요";
    const ci = codecInfo(), method = (CFG.recording || {}).transfer_method || "copy";
    const ok = ci.copy_only ? method === "copy" : ci.transfer_allowed;
    xferNote.textContent = !ok ? "이 코덱(TS / MOV / MP4)은 binary copy 전송 방식에서만 전송 가능 (bmx 는 MXF 전용)"
      : method === "bmx" ? "녹화 중인 MXF 를 bmxtranswrap 으로 재포장해서 이 경로로 전송"
      : "녹화 완료/진행 중 파일을 이 경로로 전송 (binary copy)";
    box.classList.toggle("disabled", !ch.enabled);
  };

  const devOptions = [{ value: "", label: "(선택 안 함)" }, ...DEVICES.map(d => ({ value: d.name, label: d.name }))];
  if (ch.device && !DEVICES.find(d => d.name === ch.device)) devOptions.push({ value: ch.device, label: `${ch.device} (미검출)` });
  const usedBy = name => CFG.channels.filter(c => c !== ch && c.enabled && c.device === name).map(c => c.name);

  const devSel = bind(ch, "device", "select", { options: devOptions, onchange: () => {
    const u = usedBy(ch.device);
    if (ch.device && u.length) toast(`${ch.device} 는 이미 ${u.join(", ")} 에서 사용 중`, true);
  } });

  box.append(
    el("div", { class: "hd" },
      el("b", { class: "mono" }, `#${ch.id}`),
      bind(ch, "name", "text", { onchange: refresh }),
      el("label", { class: "chk" }, bind(ch, "enabled", "bool", { onchange: refresh }), "사용"),
      recording ? el("span", { class: "pill bad" }, "녹화 중 — 변경은 다음 녹화부터") : null,
      el("span", { class: "grow" }),
      el("button", { class: "small danger", onclick: () => {
        if (recording) return toast("녹화 중인 채널은 삭제할 수 없습니다", true);
        if (!confirm(`채널 ${ch.name} 을(를) 삭제할까요?`)) return;
        CFG.channels.splice(CFG.channels.indexOf(ch), 1); setDirty(true); renderChannels();
      } }, "삭제")),
    el("div", { class: "bd kvgrid" },
      field("DeckLink 입력", devSel),
      field("녹화 코덱", bind(ch, "codec", "select", {
        options: META.codecs.map(c => ({ value: c.id, label: c.label })), onchange: refresh })),
      (proresRow.append(field("ProRes 프로파일", bind(ch, "prores_profile", "select", {
        options: [{ value: "hq", label: "HQ" }, { value: "normal", label: "422 (Normal)" }, { value: "lt", label: "LT" }] }))), proresRow),
      (fragRow.append(field("fMP4 / fMOV (fragmented)",
        el("label", { class: "chk" }, bind(ch, "fragmented", "bool"), "fragmented 로 저장"),
        "켜면: ffmpeg 가 비정상 종료돼도 그 직전까지 재생 가능 (1초 단위 조각). " +
        "끄면(기본): 일반 MP4/MOV — 편집기 호환성 최상, 단 비정상 종료 시 파일 전체를 열 수 없음. " +
        "일부 편집기(특히 Avid)는 fragmented 파일을 못 읽을 수 있으니 사용 전 확인")), fragRow),
      (proxyRow.append(field("프록시 인코더",
        el("div", { style: "display:grid;gap:2px" },
          el("label", { class: "chk" }, bind(ch, "proxy", "bool", { onchange: refresh }), "녹화 중인 MXF 로 프록시(H.264) + 카탈로깅 이미지 생성"),
          proxyNote),
        "켜면 녹화 중인 원본 MXF 를 따라 읽어 target 경로(또는 '프록시 인코더' 구역의 저장 경로)에 원본 파일명과 같은 폴더를 만들고 " +
        "그 안에 저해상도 H.264 동영상(<파일명>.mp4)과 카탈로깅 이미지(<프레임번호>.jpg)를 만듭니다. " +
        "MXF 녹화 코덱에서만 사용 가능. 전송(transfer) 켜기/끄기와는 별개.\n\n" +
        "녹화 중에 켜면 지금 녹화 중인 파일부터 바로 시작 (이미 녹화된 부분은 '녹화 중 전송 시작 속도 제한' 속도로 따라잡음). " +
        "끄면 다음 파일부터 적용 (진행 중인 프록시는 끝까지).")), proxyRow),
      field("녹화 경로 (rec_path)", pathInput(ch, "rec_path", refresh)),
      field("전송 경로 (target_path)", pathInput(ch, "target_path", refresh), () => xferNote.textContent),
      field("파일명 prefix", bind(ch, "prefix", "text", { onchange: refresh, placeholder: "예: SBS" }), "{prefix} 위치에 'prefix_' 로 들어감"),
      field("세그먼트 녹화", el("label", { class: "chk" }, bind(ch, "segment_enabled", "bool"), "파일 나누기 사용")),
      field("세그먼트 주기 (분)", bind(ch, "segment_minutes", "number", { step: "1" })),
      formatField(ch),
      field("오디오 입력 비트", bind(ch, "audio_depth", "select", {
        options: [{ value: 16, label: "16 bit (기본)" }, { value: 32, label: "32 bit (24bit 소스 보존)" }],
        onchange: () => { ch.audio_depth = Number(ch.audio_depth); } }),
        "DeckLink 에서 받는 오디오 정밀도. 16bit: 기존과 동일, 24bit SDI 오디오의 하위 8bit 가 잘림. " +
        "32bit: SDI 오디오 24bit 그대로 받아 PCM 24bit 녹화에 손실 없음 (XDCAM EX 는 저장이 16bit 라 효과 없음, AC3 는 영향 미미)"),
      field("추가 입력 옵션", bind(ch, "input_extra", "text", { placeholder: "예: -raw_format yuv422p10" }), "고급: ffmpeg decklink 입력 옵션"),
      field("파일명 예시", example, "현재 설정과 지금 시각으로 만든 파일명 (태그는 비어 있다고 가정)")));
  refresh();
  return box;
}

function renderChannels() {
  const root = document.getElementById("channels");
  root.innerHTML = "";
  CFG.channels.forEach((ch, i) => {
    if (i) root.append(el("hr", { class: "chan-sep" }));   // clear divider between channels
    root.append(channelEditor(ch));
  });
  if (!CFG.channels.length) root.append(el("div", { class: "muted" }, "채널이 없습니다."));
}

function addChannel() {
  const id = Math.max(0, ...CFG.channels.map(c => c.id)) + 1;
  const last = CFG.channels[CFG.channels.length - 1] || {};
  const used = new Set(CFG.channels.map(c => c.device));
  const free = DEVICES.find(d => !used.has(d.name));
  CFG.channels.push({ id, name: `CH${id}`, enabled: true, device: free ? free.name : "",
    format_code: "Hi59", input_extra: "", codec: last.codec || "xdcam50", prores_profile: "hq",
    rec_path: last.rec_path || "/mnt/rec", target_path: last.target_path || "", prefix: "",
    segment_enabled: true, segment_minutes: 60, audio_depth: 16, fragmented: false, proxy: false });
  setDirty(true); renderChannels();
}

// global sections --------------------------------------------------------------
function renderGlobal() {
  const r = CFG.recording, p = CFG.preview, m = CFG.mediamtx, c = CFG.control, w = CFG.watchdog, s = CFG.server;
  const staggerIn = bind(c, "batch_stagger_ms", "number");
  staggerIn.disabled = c.batch_mode === "synchronized";
  // the selected method's external tool is missing on this server (checked at server start)
  const methodWarnEl = el("div", { class: "wstat bad", style: "display:none" });
  const methodWarn = () => {
    const t = META.transfer_methods.find(m => m.method === r.transfer_method);
    const bad = t && !t.available;
    methodWarnEl.style.display = bad ? "" : "none";
    methodWarnEl.textContent = bad ? `⚠ 이 서버에서 사용 불가: ${t.detail || "도구 없음"} — 저장하면 전송은 binary copy 로 진행됨` : "";
  };
  methodWarn();
  // NTP start: ffmpeg support (checked at server start) and the system clock's NTP state
  const ntpWarnEl = el("div", { class: "wstat", style: "display:none" });
  function ntpWarn() {
    const st = META.ntp_start || {};
    if (!r.ntp_start) { ntpWarnEl.style.display = "none"; return; }
    ntpWarnEl.style.display = "";
    const bad = !st.supported ? "⚠ 이 서버의 ffmpeg 에 -wait_for_ntp 가 없음 → 저장해도 동기 시작 없이 바로 녹화"
      : st.clock_synced === false ? "⚠ 시스템 시계가 NTP 동기화되지 않음 (timedatectl) → 호스트 간 시작 프레임이 어긋날 수 있음" : "";
    ntpWarnEl.className = "wstat " + (bad ? "bad" : "ok");
    const c = st.clock;
    const q = c ? ` · 시계 품질 ${c.label}${c.precision_ms != null && c.synced ? ` ±${fmtMs(c.precision_ms)}` : ""} (${c.source || "-"})` : "";
    if (!bad && c && ["poor", "unsync"].includes(c.grade)) ntpWarnEl.className = "wstat bad";
    ntpWarnEl.textContent = (bad || `✓ ffmpeg -wait_for_ntp 지원 · 시스템 시계 NTP ${st.clock_synced ? "동기화됨" : "상태 알 수 없음"}`) + q;
    ntpWarnEl.title = clockTitle(c) + "\n\n자세히: 상단 '시간 동기 (chrony)'";
  }
  ntpWarn();
  const tmplHelp = `토큰: ${META.filename_tokens.join(" ")} — {date}/{time} 은 세그먼트마다 갱신`;
  document.getElementById("fRecording").replaceChildren(
    field("파일명 규칙", bind(r, "filename_template", "text", { onchange: renderChannels }), tmplHelp),
    field("Take 번호", el("label", { class: "chk" }, bind(r, "take_enabled", "bool", { onchange: renderChannels }), "파일명에 take 번호 [N] 넣기"),
      "켜면 파일명의 태그 뒤에 take 번호가 붙습니다: 태그_[3]_채널_날짜_시각 (태그가 없으면 [3]_채널_…).\n" +
      "파일명 규칙에 {take} 토큰을 넣으면 그 자리에 [N] 이 들어갑니다.\n\n" +
      "채널마다 STOP 할 때마다 1 씩 늘어나고 (세그먼트 전환·자동 재시작은 그대로), 녹화 화면 상단 / Gang 의 RESET TAKE 버튼으로 1 부터 다시 시작합니다. " +
      "녹화 중에 RESET 하면 지금 녹화는 그대로 두고 다음 녹화가 [1] 입니다. 서버를 재시작해도 번호는 유지됩니다."),
    field("최소 여유 공간 (GB)", bind(r, "min_free_gb", "number"), "이하로 떨어지면 녹화 자동 정지 / 전송 시작 안 함"),
    field("녹화 중 전송 시작 속도 제한 (Mbps)", bind(r, "transfer_limit_mbps", "number", { step: "10" }),
      "녹화가 이미 진행 중일 때 '전송'을 켜면, 그때까지 녹화된 부분을 따라잡느라 디스크를 최대 속도로 읽게 되어 " +
      "녹화 쓰기를 방해할 수 있음. 그런 경우(녹화 시작 후 전송 ON)에만 이 속도로 제한해서 복사. " +
      "녹화 시작 전에 켜 둔 전송은 제한 없음 (녹화 속도만큼만 따라감). 기본 300, 0 = 제한 없음.\n\n" +
      "참고: 녹화 중에는 전송을 끌 수 없음 (켜는 것만 가능)"),
    field("전송 방식", el("div", { style: "display:grid;gap:4px" }, bind(r, "transfer_method", "select", { onchange: () => { methodWarn(); renderChannels(); },
      options: META.transfer_methods.map(t => ({ value: t.method,
        label: `${{ copy: "binary copy (기본)", bmx: "bmx (bmxtranswrap)" }[t.method] || t.method}${t.available ? "" : " — 사용 불가"}` })) }),
      methodWarnEl),
      "binary copy (기본): 녹화 중인 파일을 바이트 그대로 따라가며 복사. 모든 코덱 (MXF / TS / MOV / MP4). " +
      "녹화가 끝나면 파일 앞부분(헤더)과 MXF partition 정보를 다시 맞춰 원본과 똑같은 파일이 됨.\n\n" +
      "bmx: 녹화 중인 MXF 를 bmxtranswrap 으로 읽어 새 OP1a MXF 로 재포장 (XDCAM HD422 50, ProRes MXF 만). " +
      "ffmpeg 가 만든 MXF 는 약 8.5초마다 partition 이 생겨 긴 녹화 파일을 열 때 매우 느린데 (7시간 = 약 3000개), " +
      "bmx 결과물은 partition 이 몇 개뿐이라 길이와 상관없이 바로 열림. 끝나면 원본과 길이(duration)를 비교해 검증. " +
      "TS / MOV / MP4 채널은 이 방식에서 전송 불가.\n\n변경하면 다음 파일부터 적용 (진행 중인 전송은 원래 방식으로 끝까지)."),
    field("정지 대기 (초)", bind(r, "graceful_stop_sec", "number"), "녹화 정지 시 파일 마무리 대기 시간"),
    field("NTP 동기 녹화 시작", el("div", { style: "display:grid;gap:4px" },
      el("label", { class: "chk" }, bind(r, "ntp_start", "bool", { onchange: ntpWarn }), "REC 시 정해진 NTP 시각의 프레임부터 녹화 (ffmpeg -wait_for_ntp)"),
      ntpWarnEl),
      "켜면 REC 명령을 받은 순간 '지금 + 시작 여유' 를 '시각 단위' 로 올림한 시각(예: 12:00:03.000)을 정하고, " +
      "ffmpeg 가 시스템 시계(NTP)가 그 시각에 이를 때까지 영상·소리를 버리다가 그 시각에 가장 가까운 프레임부터 녹화합니다 " +
      "(프레임 시각은 DeckLink 하드웨어 시계로 계산 → 콜백 지연과 무관).\n\n" +
      "한 번의 명령(REC, REC ALL, Gang, 예약)으로 시작하는 모든 채널이 같은 시각을 쓰므로, 시계가 NTP/PTP 로 맞춰져 있고 " +
      "입력이 genlock 되어 있으면 여러 채널·여러 호스트가 같은 입력 프레임에서 시작합니다. Gang 은 Gang 호스트가 정한 시각을 " +
      "모든 호스트에 보냅니다 (각 호스트에서도 이 옵션이 켜져 있어야 함).\n\n" +
      "타임코드와 녹화 경과 시간도 그 시각 기준입니다. 워치독 재시작 / 세그먼트 전환에는 적용하지 않음 (바로 시작). " +
      "TEST 신호에는 적용되지 않음. 패치된 ffmpeg (-wait_for_ntp) 가 필요하며, 없으면 바로 녹화."),
    field("NTP 시작 여유 (초)", bind(r, "ntp_lead_sec", "number", { step: "0.5" }),
      "REC 명령부터 시작 시각까지 최소 간격 (0.5 ~ 10, 기본 2). ffmpeg 시작·DeckLink 열기·신호 lock 시간보다 길어야 합니다. " +
      "REC ALL 이 '순차(delayed)' 모드이면 채널 간 지연 × (채널 수-1) 이 자동으로 더해집니다."),
    field("NTP 시각 단위 (초)", bind(r, "ntp_align_sec", "number", { step: "0.5" }),
      "시작 시각을 이 단위로 올림 (0 ~ 60, 기본 1 → 정각 초에 시작, 0 = 올림 없음). 여러 호스트에 따로 REC 를 보내도 " +
      "몇 ms 차이로 같은 시각을 고르게 합니다. 단위가 클수록 기다리는 시간이 길어짐 (최대 여유 + 단위)."),
    field("NTP 대기 한도 (초)", bind(r, "ntp_timeout_sec", "number", { step: "0.5" }),
      "시작 시각이 지나도 그 시각의 프레임이 오지 않을 때 (입력 신호 없음, 카드 lock 안 됨, 시계 점프 등) " +
      "시작 시각 이후 최대 이만큼 더 기다린 뒤 경고를 남기고 그냥 녹화를 시작합니다 (0.5 ~ 20, 기본 3).\n\n" +
      "ffmpeg 의 -wait_for_ntp_timeout 은 입력을 연 순간부터 세므로, svcr 는 '시작 시각까지 남은 시간 + 이 값' 을 넘깁니다 " +
      "→ 이 값을 작게 해도 시작 시각보다 먼저 녹화가 시작되지는 않습니다."),
    field("Media browser 복사 속도 제한 (Mbps)", bind(CFG.files = CFG.files || { favorites: [] }, "copy_limit_mbps", "number", { step: "10" }),
      "Media browser 에서 위 창 → 아래 창(즐겨찾기)으로 복사할 때의 최대 속도. 녹화 중인 디스크를 읽는 복사가 " +
      "녹화를 방해하지 않도록 제한할 때 사용. 0 = 제한 없음 (기본). 복사는 한 번에 하나씩 차례로 진행."),
    field("Media browser 기록 중 판정 유지 (초)", bind(CFG.files, "growing_hold_sec", "number", { step: "1", min: "2", max: "120" }),
      "파일 크기나 수정 시각이 바뀐 뒤 이 시간 동안은 '기록 중' 으로 봅니다 (2 ~ 120, 기본 10).\n\n" +
      "다른 호스트가 공유 폴더(samba)로 bmxtranswrap 전송하는 파일은 약 2초 간격으로 몰아서 써지므로, 이 값이 짧으면 " +
      "'⇣ 수신중' 표시가 켜졌다 꺼졌다 합니다. 기록 중인 파일은 재생 시 open end 로 따라가고, 이동/삭제/이름 변경이 막힙니다.\n" +
      "전송이 끝난 뒤 이 시간이 지나야 표시가 사라집니다. 이 호스트가 녹화하는 파일 (● 녹화중) 은 이 값과 관계없이 녹화가 끝날 때까지 표시."),
    field("USB 마운트 위치", bind(CFG.files, "usb_mount_base", "text", { placeholder: "/media/svcr" }),
      "Media browser 아래 창의 '💾 USB' 로 마운트한 USB 저장장치가 <이 폴더>/<볼륨 이름> 에 연결됩니다 (기본 /media/svcr).\n\n" +
      "FAT32 / exFAT / NTFS / HFS+ 를 읽기/쓰기로 마운트하고, 마운트된 볼륨은 아래 창 목록에 💾 로 나타납니다. " +
      "시스템 폴더(/etc, /usr, /var …)는 쓸 수 없습니다. 이미 마운트된 볼륨에는 다음 마운트부터 적용."));
  const x = CFG.proxy;
  const x264In = bind(x, "x264_preset", "select", { options: ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"].map(v => ({ value: v, label: v })) });
  const syncEnc = () => { x264In.disabled = x.video_encoder !== "libx264"; };
  syncEnc();
  const proxyChans = CFG.channels.filter(c => c.proxy).map(c => c.name);
  document.getElementById("fProxy").replaceChildren(
    field("사용 채널", el("span", { class: "muted" }, proxyChans.length ? proxyChans.join(", ") : "없음 (채널 설정에서 '프록시 인코더' 를 켜세요)"),
      "채널별 켜기/끄기는 위 채널 설정의 '프록시 인코더' (MXF 코덱 채널만)"),
    field("저장 경로", pathInput(x, "path", renderChannels),
      "비우면(기본) 각 채널의 전송 경로(target_path). 이 아래에 원본 파일명(확장자 제외)과 같은 폴더를 만들고 그 안에 <파일명>.mp4 와 카탈로깅 이미지를 저장"),
    field("비디오 인코더", bind(x, "video_encoder", "select", { onchange: syncEnc, options: [
      { value: "libx264", label: "libx264 (CPU, 기본)" }, { value: "h264_nvenc", label: "h264_nvenc (GPU)" }] }),
      "h264_nvenc: 프리뷰와 같은 NVENC 세션 한도를 나눠 씀 (남는 세션이 없으면 libx264). 프록시 ffmpeg 는 낮은 CPU 우선순위(nice 10)로 실행 → 녹화가 항상 우선"),
    field("x264 preset", x264In, "빠를수록 CPU 적게 사용, 화질/용량 효율은 낮아짐 (기본 veryfast)"),
    field("해상도 (세로 px)", bind(x, "height", "number", { step: "2" }), "가로는 화면비에 맞춰 자동 (360 → 640x360). 144 ~ 1080"),
    field("비디오 비트레이트 (kbps)", bind(x, "video_kbps", "number", { step: "100" }), "평균 비트레이트 (최대 1.5배). 360p 는 800 ~ 1500 정도"),
    field("키프레임 간격 (초)", bind(x, "gop_sec", "number", { step: "0.5" }), "작을수록 탐색(seek)이 정확하고 빠름, 용량은 조금 늘어남 (기본 1)"),
    field("디인터레이스", el("label", { class: "chk" }, bind(x, "deinterlace", "bool"), "yadif (인터레이스 원본의 줄무늬 제거, 프레임 수 유지)")),
    field("오디오 트랙", bind(x, "audio_tracks", "text", { placeholder: "예: 1,2 (비우면 오디오 없음)" }),
      "프록시에 넣을 원본 MXF 오디오 트랙 번호 (1~8, 쉼표로 구분). 스테레오 AAC 로 만들며 홀수 번째 → L, 짝수 번째 → R. 트랙 하나면 양쪽 같은 소리"),
    field("오디오 비트레이트 (kbps)", bind(x, "audio_kbps", "number", { step: "32" })),
    field("fragmented MP4", el("label", { class: "chk" }, bind(x, "fragmented", "bool"), "녹화 중에도 재생 가능 / 비정상 종료에도 그때까지 재생 가능 (권장)"),
      "끄면 일반 MP4 (faststart) — 프록시가 끝나야 재생 가능. 원본 MXF 의 타임코드는 MP4 타임코드 트랙으로 들어감"),
    field("카탈로깅 이미지", el("label", { class: "chk" }, bind(x, "catalog_enabled", "bool"), "장면 전환 / 일정 간격마다 JPG 생성"),
      "파일명 = 원본 파일의 프레임 번호 (0 부터, 8자리: 00012345.jpg). 첫 프레임은 항상 생성"),
    field("이미지 해상도 (세로 px)", bind(x, "catalog_height", "number", { step: "2" }), "기본 270 (480x270)"),
    field("JPG 품질", bind(x, "catalog_quality", "number", { step: "1" }), "2 (최고) ~ 31 (최저), 기본 4"),
    field("장면 전환 감도", bind(x, "scene_threshold", "number", { step: "0.05" }),
      "ffmpeg scene 점수(0~1)가 이 값보다 크면 장면 전환으로 보고 이미지 생성. 작을수록 많이 생성. 0 = 장면 전환 이미지 끔 (기본 0.3)"),
    field("장면 전환 최소 간격 (초)", bind(x, "min_gap_sec", "number", { step: "0.5" }), "플래시·빠른 컷이 이어질 때 이미지가 몰리지 않도록, 직전 이미지 후 이 시간 안의 장면 전환은 무시 (기본 1)"),
    field("일정 간격 (초)", bind(x, "interval_sec", "number", { step: "1" }), "장면 전환이 없어도 직전 이미지로부터 이 시간이 지나면 이미지 생성. 0 = 끔 (기본 10)"));
  document.getElementById("fPreview").replaceChildren(
    field("프리뷰 사용", el("label", { class: "chk" }, bind(p, "enabled", "bool"), "WebRTC 프리뷰 / 레벨미터")),
    field("NVENC 우선", el("label", { class: "chk" }, bind(p, "prefer_nvenc", "bool"), "GPU 인코딩 (없으면 libx264)")),
    field("NVENC 최대 세션", bind(p, "nvenc_max_sessions", "number"), "GeForce 는 보통 3~8"),
    field("프리뷰 높이 (px)", bind(p, "height", "number")),
    field("MediaMTX RTSP", bind(m, "rtsp_url", "text"), "접속 확인용"),
    field("MediaMTX API", bind(m, "api_url", "text"), "경로 자동 등록 (비우면 수동: /api/v1/mediamtx/yaml)"),
    field("WHEP 포트", bind(m, "whep_port", "number")),
    field("경로 prefix", bind(m, "path_prefix", "text")),
    field("UDP 시작 포트", bind(m, "udp_base_port", "number"), "채널당 5개 포트 사용"));
  document.getElementById("fControl").replaceChildren(
    field("호스트 이름", bind(s, "name", "text")),
    field("HTTP 포트", bind(s, "port", "number"), "변경 시 서버 재시작 필요"),
    field("OSC 사용", el("label", { class: "chk" }, bind(c, "osc_enabled", "bool"), "UDP OSC 제어")),
    field("OSC 포트", bind(c, "osc_port", "number")),
    field("Gang 선택 자동 해제 (분)", bind(CFG.gang, "sel_timeout_min", "number"),
      "Gang 화면의 공유 선택을 이 시간 동안 바뀌지 않으면 해제 (0 = 해제 안 함, 기본 30). 잊고 둔 선택 때문에 일괄 명령이 일부 채널에만 가는 것을 막음"),
    field("채널 일괄동작", bind(c, "batch_mode", "select", {
      options: [{ value: "delayed", label: "delayed — 채널마다 간격을 두고 순서대로" },
        { value: "synchronized", label: "synchronized — 모든 채널 동시에" }],
      onchange: () => { staggerIn.disabled = c.batch_mode === "synchronized"; } }),
      "REC ALL / STOP ALL / 입력확인 ALL (Gang·OSC 일괄 명령 포함). delayed: 여러 DeckLink 를 한꺼번에 열 때 " +
      "초기화 부하로 워치독이 동시에 걸리는 것을 막음. synchronized: 모든 채널의 시작·종료 시각이 같아짐"),
    field("채널 간 지연 (ms)", staggerIn, "delayed 일 때 채널 사이 간격 (기본 300)"),
    field("progress timeout (초)", bind(w, "progress_timeout_sec", "number")),
    field("파일 정체 timeout (초)", bind(w, "stagnation_timeout_sec", "number")),
    field("재시작 대기 (초)", bind(w, "restart_hold_sec", "number")),
    field("최대 재시작 간격 (초)", bind(w, "max_backoff_sec", "number"),
      "재시작할 때마다 대기 시간이 2배씩 늘어나고(재시작 대기 → ×2 → ×4 …) 이 값에서 멈춤"),
    field("실시간 기준 속도 (x)", bind(w, "slow_speed", "number", { step: "0.01" }),
      "최근 5초 실측 인코딩 속도가 이 값보다 느리면 '실시간을 못 따라감' (1.00 = 실시간, 기본 0.97)"),
    field("저속 허용 시간 (초)", bind(w, "slow_timeout_sec", "number"),
      "이 시간 동안 계속 느리면 인코더를 정지 후 재시작 (CPU 부족 등)"),
    field("정상 복귀 판정 (초)", bind(w, "realtime_reset_sec", "number"),
      "이 시간 동안 실시간으로 돌면 재시작 횟수/대기 시간을 초기화"));
}

// load / save -------------------------------------------------------------------
async function load() {
  [CFG, META] = await Promise.all([api("GET", "/api/v1/config"), api("GET", "/api/v1/meta")]);
  try { DEVICES = await api("GET", "/api/v1/devices/decklink"); } catch { DEVICES = []; }
  try { for (const s of await api("GET", "/api/v1/channels")) LIVE[s.id] = s; } catch { /* ignore */ }
  document.getElementById("hostname").textContent = CFG.server.name;
  showBuild("build");
  document.getElementById("errors").innerHTML = "";
  renderChannels(); renderGlobal(); setDirty(false);
}

async function save() {
  const errBox = document.getElementById("errors");
  errBox.innerHTML = "";
  try {
    CFG = await api("PUT", "/api/v1/config", CFG);
    setDirty(false);
    toast("저장되었습니다. 녹화 중이 아닌 채널에는 즉시 적용됩니다.");
    await load();
  } catch (e) {
    errBox.append(el("div", { class: "err-box" }, e.message.split("; ").join("\n")));
    window.scrollTo(0, 0);
  }
}

document.getElementById("save").onclick = save;
document.getElementById("revert").onclick = () => { if (!DIRTY || confirm("변경 내용을 버릴까요?")) load(); };
document.getElementById("addCh").onclick = addChannel;
document.getElementById("refreshDev").onclick = async () => {
  try { DEVICES = await api("GET", "/api/v1/devices/decklink?refresh=true"); renderChannels(); toast(`DeckLink ${DEVICES.length}개 검출`); }
  catch (e) { toast(e.message, true); }
};
load().catch(e => toast(e.message, true));
