"use strict";
// File explorer: two stacked panes in a resizable box.
//   top    : recording folders (rec_path of the channels)
//   bottom : favourite folders (name + path, stored in the server config)
// The server confines every operation to those folders and refuses to touch files that are
// being recorded or transferred. Clips can be dragged to mpv / VLC (HTTP Range streaming).
// Keyboard (list focused): ↑↓ move, Shift+↑↓ extend, Space select, Enter open folder,
// Backspace parent, Delete delete, F2 rename, F5 copy to the lower pane, Ctrl+A all, Esc clear.
// Copy (upper -> lower pane): "▼ 아래로 복사" button, F5, or drag rows onto the lower pane.
// "RDD9 변환": finished XDCAM HD422 MXF (entry.rdd9) rewrapped by bmxtranswrap -t rdd9 into the
// lower pane's folder. The server runs copies / rewraps one at a time; progress arrives on
// the SSE topic "filecopy". "⬇ 다운로드": selected files through the browser (one download each).
// A clip that is still being recorded plays "open end" in mpv / VLC: the server keeps the
// HTTP response open and sends the new data as the recording grows.
// Filter row: name filter on the current list (words AND, * ? wildcards; same rule as the
// server's files.name_matcher), type / extension and period selects. Enter or 🔍 searches
// every sub-folder on the server (/api/v1/files/search); result names are paths relative to
// the searched folder, so every operation (copy, RDD9, download, delete, ...) works on them.

const FX_SORTS = [
  ["mtime_desc", "최근 수정 순"], ["mtime_asc", "오래된 순"], ["name_asc", "이름 ↑"], ["name_desc", "이름 ↓"],
  ["size_desc", "크기 큰 순"], ["size_asc", "크기 작은 순"],
];
const FX = { panes: [], dragging: false, timer: null, jobs: [], jobsBox: null, doneSeen: new Set(),
  bmx: { available: false, detail: "" } };
const FX_DRAG_TYPE = "application/x-svcr-paths";

function fxTime(t) {
  const d = new Date(t * 1000), p = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
const FX_PERIODS = [["", "전체 기간"], ["today", "오늘"], ["24h", "24시간"], ["7d", "7일"], ["30d", "30일"]];
const FX_COMMON_EXT = ["mxf", "mov", "mp4", "ts", "wav", "jpg"];

// name filter: words separated by spaces must all match (case-insensitive); a word with * or ?
// is a wildcard pattern on the whole name, otherwise a substring
function fxMatcher(q) {
  const words = (q || "").toLowerCase().split(/\s+/).filter(Boolean).map(w => /[*?]/.test(w)
    ? new RegExp("^" + w.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".") + "$", "s")
    : w);
  return name => { const n = name.toLowerCase(); return words.every(w => typeof w === "string" ? n.includes(w) : w.test(n)); };
}
function fxSince(period) {
  const now = Date.now() / 1000;
  if (period === "today") { const d = new Date(); d.setHours(0, 0, 0, 0); return d.getTime() / 1000; }
  return { "24h": now - 86400, "7d": now - 7 * 86400, "30d": now - 30 * 86400 }[period] || 0;
}
function fxBase(rel) { return rel.split("/").pop(); }
function fxDir(rel) { const i = rel.lastIndexOf("/"); return i < 0 ? "" : rel.slice(0, i); }

function fxJoin(dir, name) { return (dir === "/" ? "" : dir) + "/" + name; }
function fxRawUrl(path) {
  return `${location.origin}/api/v1/files/raw${path.split("/").map(encodeURIComponent).join("/")}`;
}


class FxPane {
  constructor(kind) {
    this.kind = kind;                       // "rec" | "fav"
    this.key = `fx.${kind}`;
    this.path = null; this.data = null; this.sel = new Set(); this.cursor = null;
    this.sort = lsGet(`${this.key}.sort`, lsGet("fx.sort", "mtime_desc"));
    this.favs = [];
    this.filter = { text: "", kind: "", period: "" };
    this.search = null;     // {q, kind, ext, since, label} while showing recursive search results
    this.loadSeq = 0;
    this.build();
  }

  build() {
    const b = (label, fn, cls, title) => el("button", { class: "small " + (cls || ""), title, onclick: fn }, label);
    this.rootSel = el("select", { class: "fx-root" });
    this.rootSel.onchange = () => this.kind === "rec" ? this.open(this.rootSel.value) : this.pickFav(this.rootSel.value);
    this.rootSel.addEventListener("change", () => this.kind === "fav" && this.favButtons());
    this.crumb = el("span", { class: "fx-crumb mono" });
    this.info = el("span", { class: "fx-info" });
    this.sortSel = el("select", {}, ...FX_SORTS.map(([v, l]) => el("option", { value: v }, l)));
    this.sortSel.value = this.sort;
    this.sortSel.onchange = () => this.setSort(this.sortSel.value);
    this.allChk = el("input", { type: "checkbox", title: "전체 선택" });
    this.allChk.onchange = () => {
      this.sel.clear();
      if (this.allChk.checked) for (const e of this.entries()) if (!this.locked(e)) this.sel.add(e.name);
      this.render();
    };
    this.btn = {
      up: b("⬆ 상위", () => this.up(), "", "상위 폴더 (Backspace)"),
      mkdir: b("새 폴더", () => this.mkdir()),
      rename: b("이름 바꾸기", () => this.rename(), "", "F2"),
      move: b("이동…", () => this.move()),
      del: b("삭제", () => this.del(), "danger", "Delete"),
      url: b("재생 URL 복사", () => this.copyUrl(), "", "mpv / VLC 에서 열 수 있는 HTTP 주소 (구간 탐색 가능)"),
      copy: this.kind === "rec" ? b("▼ 아래로 복사", () => this.copyDown(), "primary",
        "선택한 파일/폴더를 아래 창(즐겨찾기)의 현재 폴더로 복사 (F5, 또는 아래 창으로 끌어다 놓기)") : null,
      rdd9: this.kind === "rec" ? b("▼ RDD9 변환", () => this.rdd9Down(), "rdd9btn") : null,
      dl: b("⬇ 다운로드", () => this.download(), "", "선택한 파일을 이 브라우저로 다운로드 (여러 개 선택 가능, 폴더 제외)"),
      refresh: b("새로고침", () => this.load()),
    };
    const favBtns = this.kind === "fav" ? [
      b("☆ 추가", () => this.editFav(null), "", "즐겨찾기 추가"),
      this.favEdit = b("편집", () => this.editFav(this.currentFav()), "", "표시 이름 / 경로 변경"),
      this.favDel = b("제거", () => this.removeFav(), "", "즐겨찾기에서 제거 (폴더는 그대로)"),
      b("💾 USB", () => fxUsbDialog(this), "usbbtn", "USB 저장장치 마운트 / 꺼내기 (FAT32 · exFAT · NTFS · HFS+)"),
      this.usbEject = b("⏏ 꺼내기", () => this.ejectUsb(), "danger", "이 USB 볼륨을 안전하게 꺼냄 (sync 후 언마운트)"),
    ] : [];
    if (this.usbEject) this.usbEject.style.display = "none";
    this.fText = el("input", { type: "search", class: "fx-ftext",
      placeholder: "이름 필터 (공백=AND, * ? 와일드카드) · Enter = 하위 폴더까지 검색",
      title: "입력하면 지금 목록을 바로 거름. Enter 또는 🔍: 이 폴더와 모든 하위 폴더에서 검색 (서버)\nEsc: 필터/검색 해제 · ↓: 목록으로\n예) news 0930   *.mxf   CH1_2026-11-30*" });
    this.fText.addEventListener("input", () => { this.filter.text = this.fText.value; this.render(); });
    this.fText.addEventListener("keydown", e => {
      if (e.key === "Enter") { e.preventDefault(); this.runSearch(); }
      else if (e.key === "Escape") { e.preventDefault(); this.clearFilter(); }
      else if (e.key === "ArrowDown") { e.preventDefault(); this.wrap.focus(); if (!this.cursor && this.rows && this.rows[0]) { this.cursor = this.rows[0].name; this.mark(); } }
    });
    this.fKind = el("select", { title: "종류 / 확장자" });
    this.fKind.onchange = () => { this.filter.kind = this.fKind.value; this.render(); };
    this.fPeriod = el("select", { title: "수정 시각" }, ...FX_PERIODS.map(([v, l]) => el("option", { value: v }, l)));
    this.fPeriod.onchange = () => { this.filter.period = this.fPeriod.value; this.render(); };
    this.fSearch = b("🔍 하위 폴더 검색", () => this.runSearch(), "", "이 폴더와 모든 하위 폴더에서 이름/종류/기간 조건으로 검색 (Enter)");
    this.fClear = b("✕ 해제", () => this.clearFilter(), "", "필터와 검색 해제 (Esc)");
    this.fNote = el("span", { class: "fx-fnote" });
    this.kindOptions([]);
    this.tbody = el("tbody");
    this.wrap = el("div", { class: "fx-wrap", tabindex: 0 },
      el("table", { class: "fx" }, el("thead", {}, el("tr", {}, el("th", { style: "width:24px" }, this.allChk),
        ...(this.ths = [["name", "이름"], ["size", "크기"], ["mtime", "수정 시각"]].map(([k, l]) => el("th", {
          "data-col": k, "data-label": l, title: "클릭: 정렬 (다시 클릭하면 반대 순서)",
          onclick: () => {
            const cur = this.sort.split("_");
            this.setSort(`${k}_${cur[0] === k && cur[1] === "asc" ? "desc" : "asc"}`);
          } }, l))), el("th", {}, "상태"))), this.tbody));
    this.wrap.addEventListener("keydown", e => this.onKey(e));
    if (this.kind === "fav") {
      // drop target for rows dragged from the upper pane = copy into this folder
      const accepts = e => e.dataTransfer && [...e.dataTransfer.types].includes(FX_DRAG_TYPE);
      this.wrap.addEventListener("dragover", e => {
        if (!accepts(e) || !this.data) return;
        e.preventDefault(); e.dataTransfer.dropEffect = "copy"; this.wrap.classList.add("drop");
      });
      this.wrap.addEventListener("dragleave", e => { if (!this.wrap.contains(e.relatedTarget)) this.wrap.classList.remove("drop"); });
      this.wrap.addEventListener("drop", e => {
        this.wrap.classList.remove("drop");
        if (!accepts(e) || !this.data) return;
        e.preventDefault();
        try { fxCopy(JSON.parse(e.dataTransfer.getData(FX_DRAG_TYPE)), this.data.path); } catch { /* ignore */ }
      });
    }
    this.node = el("div", { class: "fx-pane" },
      el("div", { class: "row fx-head" },
        el("span", { class: "fx-title" }, this.kind === "rec" ? "녹화 경로" : "즐겨찾기"),
        this.rootSel, ...favBtns, this.crumb, el("span", { class: "grow" }), this.info),
      el("div", { class: "row fx-tools" }, this.btn.up, this.btn.mkdir, this.btn.rename, this.btn.move,
        this.btn.del, this.btn.refresh, this.btn.url, this.btn.dl, this.btn.copy, this.btn.rdd9, el("span", { class: "grow" }),
        el("span", { class: "muted" }, "정렬"), this.sortSel),
      el("div", { class: "row fx-filter" }, this.fText, this.fKind, this.fPeriod, this.fSearch, this.fClear, this.fNote),
      this.wrap);
    this.markSort();
  }

  setSort(v) { this.sort = v; this.sortSel.value = v; lsSet(`${this.key}.sort`, v); this.markSort(); this.render(); }

  // ▲ / ▼ on the column the list is sorted by (also when chosen from the select)
  markSort() {
    const [k, dir] = this.sort.split("_");
    for (const th of this.ths || []) {
      const on = th.dataset.col === k;
      th.classList.toggle("sorted", on);
      th.textContent = th.dataset.label + (on ? (dir === "asc" ? " ▲" : " ▼") : "");
    }
  }
  locked(e) { return e.recording || e.busy; }

  // ---------------------------------------------------------------- filter / search
  // type select: fixed kinds + the extensions present in the list (value "ext:mxf")
  kindOptions(entries) {
    const exts = new Set(FX_COMMON_EXT);
    for (const e of entries) if (e.type === "file") { const m = /\.([^./]+)$/.exec(e.name); if (m) exts.add(m[1].toLowerCase()); }
    const cur = this.filter.kind;
    if (cur.startsWith("ext:")) exts.add(cur.slice(4));
    const key = [...exts].sort().join(",");
    if (key === this._kindKey) return;
    this._kindKey = key;
    this.fKind.replaceChildren(el("option", { value: "" }, "모든 종류"), el("option", { value: "dir" }, "폴더"),
      el("option", { value: "file" }, "파일"), el("option", { value: "active" }, "녹화·전송·복사 중"),
      ...[...exts].sort().map(x => el("option", { value: `ext:${x}` }, `.${x}`)));
    this.fKind.value = cur;
  }

  filterActive() { return !!(this.filter.text.trim() || this.filter.kind || this.filter.period); }

  passes(e) {
    const f = this.filter, k = f.kind;
    if (k === "dir" && e.type !== "dir") return false;
    if (k === "file" && e.type !== "file") return false;
    if (k === "active" && !(e.recording || e.busy || e.copying)) return false;
    if (k.startsWith("ext:") && (e.type !== "file" || !e.name.toLowerCase().endsWith("." + k.slice(4)))) return false;
    const since = fxSince(f.period);
    if (since && e.mtime < since) return false;
    return !f.text.trim() || this._match(fxBase(e.name));
  }

  async runSearch() {
    if (!this.data && !this.path) return;
    const f = this.filter, k = f.kind;
    if (!f.text.trim() && !k && !f.period) { toast("검색할 이름, 종류 또는 기간을 정하세요", true); return this.fText.focus(); }
    this.search = { q: f.text.trim(), kind: k.startsWith("ext:") ? "" : k, ext: k.startsWith("ext:") ? k.slice(4) : "",
      since: fxSince(f.period), base: this.search ? this.search.base : this.path };
    this.sel.clear(); this.cursor = null;
    await this.load();
    this.wrap.focus();
  }

  clearFilter() {
    this.filter = { text: "", kind: "", period: "" };
    this.fText.value = ""; this.fKind.value = ""; this.fPeriod.value = "";
    if (this.search) { const base = this.search.base; this.search = null; this.open(base); }
    else this.render();
  }

  // search result -> its folder, cursor on the item (filter cleared so it is visible)
  async reveal(rel) {
    const base = this.search ? this.search.base : this.path;
    const dir = fxDir(rel), name = fxBase(rel);
    this.search = null;
    this.filter = { text: "", kind: "", period: "" };
    this.fText.value = ""; this.fKind.value = ""; this.fPeriod.value = "";
    await this.open(dir ? fxJoin(base, dir) : base);
    this.cursor = name; this.mark(); this.scrollToCursor(); this.wrap.focus();
  }

  // ---------------------------------------------------------------- roots / favourites
  async init() {
    try {
      if (this.kind === "rec") {
        const roots = await api("GET", "/api/v1/files/roots");
        this.rootSel.replaceChildren(...roots.map(r => el("option", { value: r.path },
          `${r.path}  (${r.channels.join(", ")})${r.exists ? "" : " — 없음"}`)));
        const saved = lsGet(`${this.key}.path`, lsGet("fx.path", null));
        const root = roots.find(r => saved && (saved === r.path || saved.startsWith(r.path + "/"))) || roots[0];
        if (!root) return this.empty("설정된 녹화 폴더가 없습니다");
        this.rootSel.value = root.path;
        await this.open(saved && (saved === root.path || saved.startsWith(root.path + "/")) ? saved : root.path);
      } else {
        await this.loadFavs(lsGet(`${this.key}.sel`, null));
      }
    } catch (e) { toast(`Media browser: ${e.message}`, true); }
  }

  async loadFavs(selectPath) {
    this.favs = await api("GET", "/api/v1/files/favorites");
    this.rootSel.replaceChildren(...this.favs.map(f => el("option", { value: f.path, title: f.usb ? `${f.dev} → ${f.path}` : f.path },
      f.usb ? `💾 ${f.name} (USB${f.ro ? ", 읽기 전용" : ""})` : `★ ${f.name}${f.exists ? "" : " — 없음"}`)));
    if (!this.favs.length) { this.data = null; this.crumb.replaceChildren(); this.info.textContent = "";
      this.favButtons();
      return this.empty("즐겨찾기가 없습니다. '☆ 추가' 로 자주 쓰는 폴더를 등록하거나 '💾 USB' 로 USB 저장장치를 마운트하세요."); }
    const f = this.favs.find(x => selectPath && (selectPath === x.path || selectPath.startsWith(x.path + "/")))
      || this.favs[0];
    this.rootSel.value = f.path;
    this.favButtons();
    lsSet(`${this.key}.sel`, f.path);
    const saved = lsGet(`${this.key}.path`, null);
    await this.open(saved && (saved === f.path || saved.startsWith(f.path + "/")) ? saved : f.path);
  }

  currentFav() { return this.favs.find(f => f.path === this.rootSel.value) || null; }

  // 편집 / 제거 for configured favourites, ⏏ 꺼내기 for a mounted USB volume
  favButtons() {
    const f = this.currentFav();
    this.favEdit.disabled = this.favDel.disabled = !f || !!f.usb;
    this.usbEject.style.display = f && f.usb ? "" : "none";
  }

  async ejectUsb() {
    const f = this.currentFav();
    if (!f || !f.usb || !confirm(`USB '${f.name}' (${f.dev}) 을(를) 꺼낼까요?\n쓰는 중인 데이터를 디스크에 기록한 뒤 언마운트합니다.`)) return;
    try {
      await api("POST", "/api/v1/usb/unmount", { mountpoint: f.path });
      toast(`USB 꺼냄: ${f.name} — 이제 뽑아도 됩니다`);
    } catch (e) { toast(e.message, true); }
    lsSet(`${this.key}.path`, null);
    await this.loadFavs(null);
  }
  pickFav(path) { lsSet(`${this.key}.sel`, path); this.open(path); }

  async saveFavs(list, selectPath) {
    await api("PUT", "/api/v1/files/favorites", list.filter(f => !f.usb).map(f => ({ name: f.name, path: f.path })));
    lsSet(`${this.key}.path`, null);
    await this.loadFavs(selectPath);
  }

  editFav(fav) {
    const name = el("input", { type: "text", value: fav ? fav.name : "", placeholder: "표시 이름 (예: NAS 송출)" });
    const path = el("input", { type: "text", value: fav ? fav.path : (this.path || "/"), style: "flex:1" });
    const body = el("div", { class: "kvform" },
      el("label", {}, "표시 이름"), name,
      el("label", {}, "폴더 경로"), el("div", { class: "pathin" }, path, el("button", { class: "small", onclick: () =>
        pickDir(path.value || "/", p => { path.value = p; if (!name.value.trim()) name.value = p.split("/").pop() || p; }) }, "찾기")));
    modal(fav ? "즐겨찾기 편집" : "즐겨찾기 추가", body, [{ label: "취소" }, { label: "저장", cls: "primary", action: async () => {
      const item = { name: name.value.trim() || path.value.split("/").pop() || path.value, path: path.value.trim() };
      if (!item.path.startsWith("/")) { toast("절대 경로를 입력하세요", true); return true; }
      const list = this.favs.filter(f => f !== fav && !f.usb);
      if (list.some(f => f.path === item.path)) { toast("이미 등록된 경로입니다", true); return true; }
      if (fav) list.splice(this.favs.indexOf(fav), 0, item); else list.push(item);
      try { await this.saveFavs(list, item.path); toast(`즐겨찾기 ${fav ? "변경" : "추가"}: ${item.name}`); }
      catch (e) { toast(e.message, true); return true; }
    } }]);
    setTimeout(() => name.focus(), 0);
  }

  async removeFav() {
    const fav = this.currentFav();
    if (!fav || fav.usb || !confirm(`즐겨찾기 '${fav.name}' 을(를) 목록에서 뺄까요? (폴더와 파일은 그대로)`)) return;
    try { await this.saveFavs(this.favs.filter(f => f !== fav), null); toast(`즐겨찾기 제거: ${fav.name}`); }
    catch (e) { toast(e.message, true); }
  }

  // ---------------------------------------------------------------- listing
  empty(msg) {
    this.tbody.replaceChildren(el("tr", {}, el("td", { colspan: 5, class: "muted" }, msg)));
    this.buttons();
  }

  async open(path) {
    if (this.search) this.search = null;
    if (path !== this.path) {
      this.sel.clear(); this.cursor = null;
      if (this.filter.text) { this.filter.text = ""; this.fText.value = ""; }   // kind / period stay
    }
    this.path = path; lsSet(`${this.key}.path`, path);
    await this.load();
  }

  up() { if (this.data && this.data.parent) this.open(this.data.parent); }

  async load() {
    if (!this.path) return;
    const seq = ++this.loadSeq;
    try {
      let d;
      if (this.search) {
        const s = this.search;
        this.fNote.textContent = "검색 중…";
        d = await api("GET", `/api/v1/files/search?path=${encodeURIComponent(s.base)}&q=${encodeURIComponent(s.q)}`
          + `&type=${s.kind}&ext=${encodeURIComponent(s.ext)}&since=${s.since}`);
      } else {
        d = await api("GET", `/api/v1/files/list?path=${encodeURIComponent(this.path)}`);
      }
      if (seq !== this.loadSeq) return;       // a newer load (folder change / search) won
      this.data = d;
      this.path = this.data.path;
      const names = new Set(this.data.entries.map(e => e.name));
      for (const n of [...this.sel]) if (!names.has(n)) this.sel.delete(n);
      if (this.cursor && !names.has(this.cursor)) this.cursor = null;
    } catch (e) {
      if (seq !== this.loadSeq) return;
      this.data = null;
      this.fNote.textContent = "";
      this.tbody.replaceChildren(el("tr", {}, el("td", { colspan: 5, class: "err" }, e.message)));
      return this.buttons();
    }
    this.render();
  }

  entries() {
    if (!this.data) return [];
    const [k, dir] = this.sort.split("_"), m = dir === "asc" ? 1 : -1;
    const val = e => k === "name" ? fxBase(e.name).toLowerCase() : e[k];
    this._match = fxMatcher(this.filter.text);
    return this.data.entries.filter(e => this.passes(e)).sort((a, b) => {
      if (a.type !== b.type) return a.type === "dir" ? -1 : 1;     // folders first
      return (val(a) > val(b) ? 1 : val(a) < val(b) ? -1 : 0) * m;
    });
  }

  render() {
    const d = this.data;
    if (!d) return;
    const rel = d.path.slice(d.root.length).split("/").filter(Boolean);
    const link = (label, target) => el("a", { href: "#", onclick: ev => { ev.preventDefault(); this.open(target); } }, label);
    const parts = [link(d.root, d.root)];
    let acc = d.root;
    for (const p of rel) { acc = fxJoin(acc, p); parts.push(" / ", link(p, acc)); }
    if (d.search) parts.push(el("span", { class: "fx-sbadge" }, "🔍 하위 폴더 검색 결과"));
    this.crumb.replaceChildren(...parts);
    this.kindOptions(d.entries);
    this.rows = this.entries();
    // a selection hidden by the filter must not be copied / deleted unseen
    const visible = new Set(this.rows.map(e => e.name));
    for (const n of [...this.sel]) if (!visible.has(n)) this.sel.delete(n);
    if (this.cursor && !visible.has(this.cursor)) this.cursor = null;
    const shown = this.rows, files = shown.filter(e => e.type === "file");
    const recN = files.filter(e => e.recording && !e.incoming).length, inN = files.filter(e => e.incoming).length;
    this.info.textContent = `폴더 ${shown.length - files.length} · 파일 ${files.length} (${fmt.bytes(files.reduce((a, e) => a + e.size, 0))})`
      + (recN ? ` · 녹화중 ${recN}` : "") + (inN ? ` · 수신중 ${inN}` : "") + (d.disk ? ` · 여유 ${fmt.bytes(d.disk.free)}` : "");
    const fon = this.filterActive();
    this.fText.classList.toggle("on", !!this.filter.text.trim());
    this.fKind.classList.toggle("on", !!this.filter.kind);
    this.fPeriod.classList.toggle("on", !!this.filter.period);
    this.fClear.disabled = !fon && !d.search;
    if (d.search) {
      const s = d.search;
      this.fNote.textContent = `검색 ${s.count}건${s.truncated ? " (일부만 — 조건을 좁히세요)" : ""} · 폴더 ${s.dirs}개 · ${s.elapsed}s`
        + (shown.length !== d.entries.length ? ` · 표시 ${shown.length}` : "");
      this.fNote.className = "fx-fnote" + (s.truncated ? " warn" : "");
    } else {
      this.fNote.textContent = fon ? `표시 ${shown.length} / ${d.entries.length}` : "";
      this.fNote.className = "fx-fnote";
    }

    const trs = this.rows.map(e => {
      const locked = this.locked(e);
      const full = fxJoin(d.path, e.name);
      const chk = el("input", { type: "checkbox", disabled: locked || null, checked: this.sel.has(e.name) || null });
      chk.onchange = () => { chk.checked ? this.sel.add(e.name) : this.sel.delete(e.name); this.cursor = e.name; this.mark(); };
      const base = fxBase(e.name), sub = d.search ? fxDir(e.name) : "";
      const where = sub || d.search ? el("a", { href: "#", class: "fx-where mono", title: "이 폴더로 이동 (더블클릭 / Enter 도 같음)",
        onclick: ev => { ev.preventDefault(); this.reveal(e.name); } }, sub ? `${sub}/` : "./") : null;
      const name = e.type === "dir"
        ? el("span", {}, el("a", { href: "#", onclick: ev => { ev.preventDefault(); this.open(full); } }, "📁 " + base), where)
        : el("span", {}, (e.incoming ? "⇣ " : e.recording ? "🔴 " : "🎞 ") + base, where);
      const tr = el("tr", {
        class: [e.incoming ? "incoming" : e.recording ? "rec" : "", this.sel.has(e.name) ? "sel" : "", this.cursor === e.name ? "cur" : ""].join(" "),
        title: e.type === "file" ? `${e.name}\n끌어서 mpv / VLC 에 놓으면 재생 (HTTP 스트리밍)`
          + (e.incoming ? "\n수신 중: 다른 호스트/프로그램이 이 파일에 쓰고 있음 (최근 크기 변화 감지). 들어오는 만큼 계속 재생됩니다 (open end)"
            : e.recording ? "\n녹화 중: 이 호스트가 녹화하는 파일. 녹화가 진행되는 만큼 계속 재생됩니다 (open end)" : "")
          + (e.rdd9 ? "\nRDD9 변환 가능 (XDCAM HD422 MXF)" : "")
          + (this.kind === "rec" ? "\n아래 창에 놓으면 복사" : "") : e.name,
        draggable: e.type === "file" || (this.kind === "rec" && !locked) ? "true" : null,
      }, el("td", {}, chk), el("td", { class: "nm" }, name),
        el("td", { class: "mono num" }, e.type === "dir" ? "" : fmt.bytes(e.size)),
        el("td", { class: "mono" }, fxTime(e.mtime)),
        el("td", {}, e.incoming ? el("span", { class: "fx-in", title: "다른 호스트/프로그램이 쓰는 중 (크기 변화 감지)" }, "⇣ 수신중")
          : e.recording ? el("span", { class: "fx-rec", title: "이 호스트가 녹화 중" }, "● 녹화중")
          : e.copying ? el("span", { class: "fx-busy" }, "복사중")
          : e.busy ? el("span", { class: "fx-busy" }, "전송중") : ""));
      tr.addEventListener("mousedown", ev => {
        if (ev.target.closest("input,a")) return;
        this.cursor = e.name;
        if (ev.ctrlKey || ev.metaKey) { if (!locked) this.sel.has(e.name) ? this.sel.delete(e.name) : this.sel.add(e.name); }
        this.mark();   // update in place: rebuilding the row would cancel a drag / double-click
      });
      tr._chk = chk; tr._entry = e;
      tr.addEventListener("dblclick", () => { if (e.type === "dir") this.open(full); else if (d.search) this.reveal(e.name); });
      tr.addEventListener("dragstart", ev => {
        ev.dataTransfer.effectAllowed = "copyLink";
        if (e.type === "file") {
          const url = fxRawUrl(full);
          ev.dataTransfer.setData("text/uri-list", url);
          ev.dataTransfer.setData("text/plain", url);
        }
        if (this.kind === "rec" && !locked) {   // a clip being recorded can be played, not copied
          // dragging a selected row carries the whole selection to the lower pane
          const names = this.sel.has(e.name) ? [...this.sel].filter(n => (this.rows || []).some(r => r.name === n && !this.locked(r))) : [e.name];
          ev.dataTransfer.setData(FX_DRAG_TYPE, JSON.stringify(names.map(n => fxJoin(d.path, n))));
        }
        FX.dragging = true;
      });
      tr.addEventListener("dragend", () => { FX.dragging = false; });
      return tr;
    });
    this.trs = trs;
    this.tbody.replaceChildren(...trs);
    if (!trs.length) this.tbody.append(el("tr", {}, el("td", { colspan: 5, class: "muted" },
      d.search ? "(검색 결과 없음)" : d.entries.length ? `(필터에 맞는 항목 없음 — 전체 ${d.entries.length}개)` : "(비어 있음)")));
    this.buttons();
  }

  mark() {
    for (const tr of this.trs || []) {
      const n = tr._entry.name;
      tr.classList.toggle("sel", this.sel.has(n));
      tr.classList.toggle("cur", this.cursor === n);
      tr._chk.checked = this.sel.has(n);
    }
    this.buttons();
  }

  buttons() {
    const n = this.sel.size, has = !!this.data;
    this.btn.up.disabled = !has || !this.data.parent;
    this.btn.mkdir.disabled = !has;
    this.btn.rename.disabled = n !== 1;
    this.btn.move.disabled = n === 0;
    this.btn.del.disabled = n === 0;
    this.btn.refresh.disabled = !has;
    this.btn.url.disabled = !this.urlTarget();
    if (this.btn.copy) {
      const dst = FX.panes[1] && FX.panes[1].data;
      this.btn.copy.disabled = !this.copyTargets().length || !dst;
      this.btn.copy.title = dst ? `선택 항목을 아래 창 폴더로 복사 (F5)\n→ ${dst.path}` : "아래 창(즐겨찾기)에 폴더를 먼저 여세요";
      const why = this.rdd9Block(dst);
      this.btn.rdd9.disabled = !!why;
      this.btn.rdd9.title = "녹화 파일을 bmxtranswrap 으로 RDD9 (XDCAM HD422, Sony 호환 MXF) 로 다시 감싸서 아래 창 폴더에 저장"
        + "\n(재인코딩 없음 · 파일당 디스크 복사 수준 시간 · 원본은 그대로)"
        + (why ? `\n\n사용 불가: ${why}` : `\n→ ${dst.path}`);
    }
    const dl = this.downloadTargets();
    this.btn.dl.disabled = !dl.length;
    this.btn.dl.textContent = dl.length > 1 ? `⬇ 다운로드 (${dl.length})` : "⬇ 다운로드";
    const selectable = has ? (this.rows || []).filter(e => !this.locked(e)).length : 0;
    this.allChk.checked = n > 0 && n === selectable;
  }

  // ---------------------------------------------------------------- keyboard
  scrollToCursor() {
    const tr = this.tbody.querySelector("tr.cur");
    if (tr) tr.scrollIntoView({ block: "nearest" });
  }

  onKey(e) {
    if (e.target !== this.wrap || !this.data) return;
    const rows = this.rows || [];
    let i = rows.findIndex(r => r.name === this.cursor);
    const cur = rows[i];
    const moveTo = j => {
      if (!rows.length) return;
      j = Math.max(0, Math.min(rows.length - 1, j));
      const target = rows[j];
      if (e.shiftKey && !this.locked(target)) {
        if (cur && !this.locked(cur)) this.sel.add(cur.name);
        this.sel.add(target.name);
      }
      this.cursor = target.name; this.mark(); this.scrollToCursor();
    };
    const page = Math.max(1, Math.floor(this.wrap.clientHeight / 26) - 1);
    let handled = true;
    switch (e.key) {
      case "ArrowDown": moveTo(i < 0 ? 0 : i + 1); break;
      case "ArrowUp": moveTo(i < 0 ? 0 : i - 1); break;
      case "PageDown": moveTo(i + page); break;
      case "PageUp": moveTo(i - page); break;
      case "Home": moveTo(0); break;
      case "End": moveTo(rows.length - 1); break;
      case " ":
        if (cur && !this.locked(cur)) { this.sel.has(cur.name) ? this.sel.delete(cur.name) : this.sel.add(cur.name); this.mark(); }
        if (cur) moveTo(i + 1);
        break;
      case "Enter":
        if (cur && cur.type === "dir") this.open(fxJoin(this.data.path, cur.name));
        else if (cur && this.data.search) this.reveal(cur.name);
        break;
      case "/": this.fText.focus(); this.fText.select(); break;
      case "Backspace": {
        if (this.data.search) { this.clearFilter(); break; }
        const from = this.data.path.split("/").pop();
        if (this.data.parent) this.open(this.data.parent).then(() => { this.cursor = from; this.render(); this.scrollToCursor(); });
        break;
      }
      case "Delete": if (this.sel.size) this.del(); break;
      case "F2": if (this.sel.size === 1) this.rename(); break;
      case "F5": if (this.kind === "rec") this.copyDown(); break;
      case "Escape":
        if (this.sel.size) { this.sel.clear(); this.mark(); }
        else if (this.filterActive() || this.data.search) this.clearFilter();
        break;
      default:
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a") { this.allChk.checked = true; this.allChk.onchange(); }
        else handled = false;
    }
    if (handled) e.preventDefault();
  }

  // ---------------------------------------------------------------- operations
  report(results, verb) {
    const bad = results.filter(r => !r.ok);
    if (bad.length) toast(`${verb} 실패 ${bad.length}건: ${bad.map(r => r.error).join(" / ")}`, true);
    else toast(`${verb} 완료 (${results.length}건)`);
  }

  async refreshAll() { for (const p of FX.panes) if (p.data) await p.load(); }

  async mkdir() {
    const name = prompt("새 폴더 이름");
    if (!name) return;
    try { await api("POST", "/api/v1/files/mkdir", { path: this.path, name }); await this.refreshAll(); toast(`폴더 생성: ${name}`); }
    catch (e) { toast(e.message, true); }
    this.wrap.focus();
  }

  async rename() {
    const [old] = [...this.sel];
    const oldBase = fxBase(old), dir = fxDir(old);
    const name = prompt("새 이름", oldBase);
    if (!name || name === oldBase) return this.wrap.focus();
    try {
      await api("POST", "/api/v1/files/rename", { path: fxJoin(this.data.path, old), new_name: name });
      this.sel.clear(); this.cursor = dir ? `${dir}/${name}` : name; await this.refreshAll(); toast(`이름 변경: ${oldBase} → ${name}`);
    } catch (e) { toast(e.message, true); }
    this.wrap.focus();
  }

  async del() {
    const names = [...this.sel];
    if (!confirm(`${names.length}개 항목을 삭제할까요? 되돌릴 수 없습니다.\n\n${names.slice(0, 10).join("\n")}${names.length > 10 ? "\n…" : ""}`)) return this.wrap.focus();
    try {
      const r = await api("POST", "/api/v1/files/delete", { paths: names.map(n => fxJoin(this.path, n)) });
      this.sel.clear(); await this.refreshAll(); this.report(r.results, "삭제");
    } catch (e) { toast(e.message, true); }
    this.wrap.focus();
  }

  // selection, or the cursor row when nothing is selected
  copyTargets() {
    if (!this.data) return [];
    const names = this.sel.size ? [...this.sel] : (this.cursor ? [this.cursor] : []);
    return names.filter(n => this.data.entries.some(e => e.name === n && !this.locked(e)))
      .map(n => fxJoin(this.data.path, n));
  }

  // why the RDD9 button is disabled ("" = usable): only finished MPEG-2 422 MXF files qualify
  rdd9Block(dst) {
    if (!FX.bmx.available) return `서버에 bmxtranswrap 이 없음 (${FX.bmx.detail || "not found"})`;
    if (!dst) return "아래 창(즐겨찾기)에 저장할 폴더를 먼저 여세요";
    if (!this.data) return "목록 없음";
    const names = this.sel.size ? [...this.sel] : (this.cursor ? [this.cursor] : []);
    if (!names.length) return "MXF 파일을 선택하세요";
    const ents = names.map(n => this.data.entries.find(e => e.name === n)).filter(Boolean);
    const bad = ents.filter(e => !e.rdd9);
    if (!ents.length || bad.length) {
      const e = bad[0] || {};
      return e.type === "dir" ? `폴더는 변환할 수 없음: ${e.name}`
        : e.recording ? `녹화 중인 파일: ${e.name}`
        : e.busy ? `전송/복사 중인 파일: ${e.name}`
        : `RDD9 로 변환할 수 없는 파일 (MPEG-2 422P@HL Long GOP MXF 만 가능): ${e.name || "-"}`;
    }
    return "";
  }

  rdd9Down() {
    const dst = FX.panes[1] && FX.panes[1].data;
    const why = this.rdd9Block(dst);
    if (why) return toast(why, true);
    const names = this.sel.size ? [...this.sel] : [this.cursor];
    const paths = names.map(n => fxJoin(this.data.path, n));
    const size = this.data.entries.filter(e => names.includes(e.name)).reduce((a, e) => a + e.size, 0);
    const what = names.length === 1 ? names[0] : `${names.length}개 파일`;
    if (!confirm(`${what} (${fmt.bytes(size)}) 을(를) RDD9 로 변환할까요?\n\nbmxtranswrap -t rdd9 → ${dst.path}\n(같은 이름으로 저장, 원본은 그대로)`)) return;
    api("POST", "/api/v1/files/rdd9", { paths, dest: dst.path })
      .then(j => { toast(`RDD9 변환 시작: ${what} (${fmt.bytes(j.total)})`); this.sel.clear(); this.mark(); })
      .catch(e => toast(`RDD9 변환 불가: ${e.message}`, true));
  }

  // files to download: the selection (folders and clips still being recorded skipped), or the cursor row
  downloadTargets() {
    if (!this.data) return [];
    const names = this.sel.size ? [...this.sel] : (this.cursor ? [this.cursor] : []);
    return names.map(n => this.data.entries.find(e => e.name === n))
      .filter(e => e && e.type === "file" && !e.recording).map(e => fxJoin(this.data.path, e.name));
  }

  download() {
    const paths = this.downloadTargets();
    if (!paths.length) return toast("다운로드할 파일을 선택하세요 (폴더, 녹화 중인 파일 제외)", true);
    // one hidden <a download> per file, spaced out: browsers drop clicks that come too fast
    // (Chrome asks once whether this site may download several files)
    paths.forEach((p, i) => setTimeout(() => {
      const a = el("a", { href: `${fxRawUrl(p)}?download=1`, download: p.split("/").pop(), style: "display:none" });
      document.body.append(a); a.click(); a.remove();
    }, i * 500));
    toast(paths.length === 1 ? `다운로드: ${paths[0].split("/").pop()}`
      : `${paths.length}개 파일 다운로드 시작 — 브라우저가 '여러 파일 다운로드' 허용을 물으면 허용하세요`);
  }

  copyDown() {
    const dst = FX.panes[1] && FX.panes[1].data;
    if (!dst) return toast("아래 창(즐겨찾기)에 복사할 폴더를 먼저 여세요", true);
    const paths = this.copyTargets();
    if (!paths.length) return toast("복사할 파일/폴더를 선택하세요", true);
    fxCopy(paths, dst.path);
  }

  urlTarget() {
    if (!this.data) return null;
    const files = this.data.entries.filter(e => e.type === "file");
    const pick = this.sel.size === 1 ? [...this.sel][0] : this.cursor;
    const f = files.find(e => e.name === pick);
    return f ? fxJoin(this.data.path, f.name) : null;
  }

  async copyUrl() {
    const p = this.urlTarget();
    if (!p) return;
    try { await copyText(fxRawUrl(p)); toast(`재생 URL 복사됨 — mpv / VLC '네트워크 스트림 열기' 에 붙여넣기`); }
    catch (e) { toast(`복사 실패: ${e.message}`, true); }
  }

  // folder picker limited to this pane's root folder (same disk only on the server side)
  move() {
    const names = [...this.sel];
    const root = this.data.root;
    const cur = el("div", { class: "mono" });
    const list = el("div", { style: "display:grid;gap:2px;max-height:45vh;overflow:auto" });
    let here = this.path;
    const load = async (p) => {
      try {
        const r = await api("GET", `/api/v1/files/list?path=${encodeURIComponent(p)}`);
        here = r.path; cur.textContent = r.path; list.replaceChildren();
        if (r.parent) list.append(el("button", { class: "small", style: "text-align:left", onclick: () => load(r.parent) }, "⬆ .."));
        for (const e of r.entries.filter(x => x.type === "dir").sort((a, b) => a.name.localeCompare(b.name))) {
          const full = fxJoin(r.path, e.name);
          const self = r.path === this.path && names.includes(e.name);
          list.append(el("button", { class: "small", style: "text-align:left", disabled: self || null,
            onclick: () => load(full) }, "📁 " + e.name + (self ? " (이동 대상)" : "")));
        }
      } catch (e) { toast(e.message, true); }
    };
    modal(`이동 — ${names.length}개 항목`, el("div", { style: "display:grid;gap:8px" },
      el("div", { class: "muted" }, `옮길 폴더를 고르세요 (${root} 안에서만, 같은 디스크)`), cur, list), [
      { label: "취소" },
      { label: "여기로 이동", cls: "primary", action: async () => {
        if (here === this.path) { toast("같은 폴더입니다", true); return true; }
        try {
          const r = await api("POST", "/api/v1/files/move", { paths: names.map(n => fxJoin(this.path, n)), dest: here });
          this.sel.clear(); await this.refreshAll(); this.report(r.results, "이동");
        } catch (e) { toast(e.message, true); return true; }
      } }]);
    load(this.path);
  }
}

// ---------------------------------------------------------------- copy jobs
// ---------------------------------------------------------------- USB storage
// Lists only devices attached through USB (the server never scans SAN / system disks).
function fxUsbDialog(pane) {
  const list = el("div", { class: "usb-list" }, el("div", { class: "muted" }, "USB 장치 확인 중…"));
  const note = el("div", { class: "muted usb-note" });
  let busy = false, timer = null;
  const act = async (label, fn) => {
    if (busy) return; busy = true; list.classList.add("busy");
    try { await fn(); } catch (e) { toast(`${label}: ${e.message}`, true); }
    busy = false; list.classList.remove("busy"); await refresh(true);
  };
  const draw = (d) => {
    draw.last = d;
    const rows = [];
    for (const s of d.stale || []) rows.push(el("div", { class: "usb-part stale" },
      el("span", { class: "usb-name" }, "⚠ 분리됨"), el("span", { class: "mono" }, s.mountpoint),
      el("span", { class: "muted" }, `${s.source} 장치가 언마운트 없이 뽑혔습니다`), el("span", { class: "grow" }),
      el("button", { class: "small danger", onclick: () => act("정리", () => api("POST", "/api/v1/usb/unmount", { mountpoint: s.mountpoint })) }, "정리 (언마운트)")));
    for (const disk of d.devices || []) {
      rows.push(el("div", { class: "usb-disk" }, "🔌 ", el("b", {}, [disk.vendor, disk.model].filter(Boolean).join(" ") || disk.name),
        el("span", { class: "muted" }, ` ${disk.dev} · ${fmt.bytes(disk.size)}`)));
      for (const p of disk.parts) {
        const btns = [];
        if (p.mounted) {
          btns.push(el("button", { class: "small", onclick: async () => {
            modalClose(); await pane.loadFavs(p.mountpoint); } }, "열기"));
          btns.push(el("button", { class: "small danger", onclick: () => act("꺼내기", async () => {
            await api("POST", "/api/v1/usb/unmount", { mountpoint: p.mountpoint });
            toast(`USB 꺼냄: ${p.label || p.name} — 이제 뽑아도 됩니다`);
            if (pane.currentFav() && pane.currentFav().path === p.mountpoint) lsSet(`${pane.key}.path`, null);
            await pane.loadFavs(null);
          }) }, "⏏ 꺼내기"));
        } else if (p.supported && d.can_mount) {
          btns.push(el("button", { class: "small primary", onclick: () => act("마운트", async () => {
            const r = await api("POST", "/api/v1/usb/mount", { dev: p.dev });
            toast(r.warning ? `마운트: ${r.mountpoint} — ${r.warning}` : `마운트: ${r.mountpoint} (읽기/쓰기)`, !!r.warning);
            await pane.loadFavs(r.mountpoint);
          }) }, "마운트"));
        }
        rows.push(el("div", { class: "usb-part" + (p.mounted ? " on" : "") + (p.supported ? "" : " off") },
          el("span", { class: "usb-name" }, p.label || p.name),
          el("span", { class: "usb-fs" }, p.fs),
          el("span", { class: "muted" }, `${p.dev} · ${fmt.bytes(p.size)}`),
          el("span", { class: p.mounted ? "usb-mp mono" : "muted" }, p.mounted
            ? `${p.mountpoint}${p.ro ? " (읽기 전용)" : ""}` : (p.reason || "마운트 안 됨")),
          el("span", { class: "grow" }), ...btns));
      }
    }
    if (!rows.length) rows.push(el("div", { class: "muted" }, "연결된 USB 저장장치가 없습니다. 꽂은 뒤 몇 초 기다리세요."));
    list.replaceChildren(...rows);
    note.textContent = `마운트 위치: ${d.base}/<볼륨 이름> · 읽기/쓰기, 파일 소유자 무관(umask 000)` +
      (d.root ? "" : " · 서버가 root 가 아니어서 udisksctl 로 마운트 (위치는 udisks 가 정함)") +
      (d.can_mount ? "" : " · 마운트 불가: root 권한 또는 udisksctl 필요") +
      (d.truncated ? ` · USB 디스크가 ${d.limit}개를 넘어 일부만 표시` : "");
  };
  const refresh = async (force) => {
    if (busy) return;
    try { draw(await api("GET", `/api/v1/usb${force ? "?force=true" : ""}`)); }
    catch (e) { list.replaceChildren(el("div", { class: "err" }, e.message)); }
  };
  const m = modal("💾 USB 저장장치", el("div", {}, list, note), [{ label: "닫기" }]);
  const modalClose = () => m.close();
  // stop polling once the dialog is gone (closed by button, backdrop or 열기)
  timer = setInterval(() => { if (!m.bg.isConnected) clearInterval(timer); else refresh(false); }, 2000);
  refresh(true);
}

async function fxCopy(paths, dest) {
  const names = paths.map(p => p.split("/").pop());
  const size = FX.panes[0] && FX.panes[0].data ? FX.panes[0].data.entries
    .filter(e => names.includes(e.name) && e.type === "file").reduce((a, e) => a + e.size, 0) : 0;
  const what = names.length === 1 ? names[0] : `${names.length}개 항목`;
  if (!confirm(`${what}${size ? ` (${fmt.bytes(size)}${names.length > 1 ? "+" : ""})` : ""} 을(를) 복사할까요?\n\n→ ${dest}`)) return;
  try {
    const j = await api("POST", "/api/v1/files/copy", { paths, dest });
    toast(`복사 시작: ${what} (${j.files_total}개 파일, ${fmt.bytes(j.total)})`);
    FX.panes[0].sel.clear(); FX.panes[0].mark();
  } catch (e) { toast(`복사 불가: ${e.message}`, true); }
}

function fxJobs(list) {
  FX.jobs = list || [];
  const box = FX.jobsBox;
  if (!box) return;
  // refresh the lower pane when a job into its folder finishes
  for (const j of FX.jobs) if (j.state !== "queued" && j.state !== "copying" && !FX.doneSeen.has(j.id)) {
    FX.doneSeen.add(j.id);
    if (FX.panes.some(p => p.data && p.data.path === j.dest)) FX.panes.forEach(p => p.data && p.load());
  }
  if (!FX.jobs.length) { box.replaceChildren(); box.style.display = "none"; return; }
  box.style.display = "";
  const st = { queued: "대기", copying: "복사 중", done: "완료", error: "실패", cancelled: "취소됨" };
  const stR = { ...st, copying: "변환 중" };
  const finished = FX.jobs.filter(j => j.state !== "queued" && j.state !== "copying").length;
  box.replaceChildren(
    el("div", { class: "row fx-jobs-hd" }, el("b", {}, "복사 / 변환 작업"), el("span", { class: "grow" }),
      finished ? el("button", { class: "small", onclick: () => api("POST", "/api/v1/files/copy/clear").catch(e => toast(e.message, true)) },
        `완료 목록 지우기 (${finished})`) : null),
    ...[...FX.jobs].reverse().map(j => {
      const active = j.state === "queued" || j.state === "copying";
      const name = j.names.length === 1 ? j.names[0] : `${j.names[0]} 외 ${j.names.length - 1}개`;
      const detail = j.state === "copying"
        ? `${j.pct}% · ${fmt.bytes(j.copied)} / ${fmt.bytes(j.total)} · 파일 ${j.files_done}/${j.files_total}`
          + (j.rate_mbps ? ` · ${j.rate_mbps} Mbps` : "") + (j.eta != null ? ` · 남은 시간 ${fmt.dur(j.eta)}` : "")
          + (j.current && j.files_total > 1 ? ` · ${j.current}` : "")
        : j.state === "done" ? `${fmt.bytes(j.total)} · 파일 ${j.files_total}개 · ${fmt.dur(j.elapsed)}`
        : j.state === "queued" ? `${fmt.bytes(j.total)} · 파일 ${j.files_total}개 · 앞 작업이 끝나면 시작`
        : `${j.error || ""} (${j.files_done}/${j.files_total} 파일 완료)`;
      const rdd9 = j.kind === "rdd9";
      return el("div", { class: `fx-job ${j.state}` },
        el("div", { class: "row" }, el("span", { class: `fx-jst ${j.state}` }, (rdd9 ? stR : st)[j.state] || j.state),
          rdd9 ? el("span", { class: "fx-kind", title: "bmxtranswrap -t rdd9 (재인코딩 없이 다시 감싸기)" }, "RDD9") : null,
          el("span", { class: "nm", title: j.sources.join("\n") }, name), el("span", { class: "muted mono dst", title: j.dest }, `→ ${j.dest}`),
          el("span", { class: "grow" }),
          active ? el("button", { class: "small danger", onclick: () => {
            if (j.state === "copying" && !confirm(`'${name}' ${rdd9 ? "변환" : "복사"}을 취소할까요? (작업 중이던 파일만 지워지고, 이미 끝난 파일은 남습니다)`)) return;
            api("POST", `/api/v1/files/copy/${j.id}/cancel`).catch(e => toast(e.message, true));
          } }, "취소") : null),
        xferBar(j.state === "done" ? 100 : j.pct, j.state === "copying"),
        el("div", { class: "muted fx-jdetail" }, detail));
    }));
}

// ---------------------------------------------------------------- layout (split + height)
function fxDrag(handle, onMove) {
  handle.addEventListener("pointerdown", e => {
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    handle.classList.add("on");
    const move = ev => onMove(ev);
    const up = () => {
      handle.classList.remove("on");
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
  });
}

function buildFileExplorer() {
  const top = new FxPane("rec"), bottom = new FxPane("fav");
  FX.panes = [top, bottom];
  const box = el("div", { class: "fx-box" });
  const splitter = el("div", { class: "fx-split", title: "끌어서 위/아래 창 높이 조절" });
  const resizer = el("div", { class: "fx-resize", title: "끌어서 Media browser 전체 높이 조절" });
  let split = lsGet("fx.split", 0.5), height = lsGet("fx.height", 620);
  const apply = () => {
    box.style.height = `${height}px`;
    top.node.style.flex = `${split} 1 0`;
    bottom.node.style.flex = `${1 - split} 1 0`;
  };
  fxDrag(splitter, ev => {
    const r = box.getBoundingClientRect();
    split = Math.max(0.12, Math.min(0.88, (ev.clientY - r.top) / r.height));
    lsSet("fx.split", split); apply();
  });
  fxDrag(resizer, ev => {
    height = Math.max(260, Math.min(3000, Math.round(ev.clientY - box.getBoundingClientRect().top)));
    lsSet("fx.height", height); apply();
  });
  box.append(top.node, splitter, bottom.node);
  apply();
  FX.jobsBox = el("div", { class: "fx-jobs", style: "display:none" });
  document.getElementById("filesBody").replaceChildren(box, resizer, FX.jobsBox,
    el("div", { class: "fx-help muted" },
      "목록 클릭 후 키보드: ↑↓ 이동 · Shift+↑↓ 범위 선택 · Space 선택 · Ctrl+클릭 여러 개 선택 · Enter 폴더 열기 · Backspace 상위 · Delete 삭제 · F2 이름 바꾸기 · F5 아래 창으로 복사 · Ctrl+A 전체 — " +
      "클립을 mpv / VLC 창으로 끌어다 놓으면 바로 재생 (HTTP 구간 탐색 지원, 녹화 중인 파일은 녹화되는 만큼 계속 재생) — " +
      "제목 열을 클릭하면 정렬 (▲ 오름차순 / ▼ 내림차순) — " +
      "필터: 입력하면 지금 목록을 거름 (공백=AND, * ? 와일드카드), Enter/🔍 = 하위 폴더까지 검색, 목록에서 / = 필터 입력, Esc = 해제, " +
      "검색 결과를 더블클릭/Enter 하면 그 폴더로 이동"));
}

function fxInit() {
  for (const p of FX.panes) p.init();
  api("GET", "/api/v1/info").then(i => { FX.bmx = i.bmx || FX.bmx; for (const p of FX.panes) p.buttons(); }).catch(() => {});
  api("GET", "/api/v1/files/copy").then(l => { for (const j of l) if (j.state !== "queued" && j.state !== "copying") FX.doneSeen.add(j.id); fxJobs(l); })
    .catch(() => {});
}

// refresh every 2 s while the panel is open and the tab is visible (recording marks, sizes)
function fxAutoRefresh(panel) {
  clearInterval(FX.timer);
  FX.timer = setInterval(() => {
    if (document.hidden || panel.classList.contains("collapsed") || document.querySelector(".modal-bg") || FX.dragging) return;
    // search results are not re-run every 2 s (a recursive walk); 새로고침 re-runs them
    for (const p of FX.panes) if (p.data && !p.search) p.load();
  }, 2000);
}
