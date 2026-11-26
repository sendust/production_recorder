"use strict";
// File explorer for the recording folders (rec_path). The server confines every operation
// to those folders and refuses to touch files that are being recorded or transferred.

const FX = {
  root: null, path: null, data: null, sel: new Set(),
  sort: lsGet("fx.sort", "mtime_desc"), timer: null,
};

const FX_SORTS = [
  ["mtime_desc", "최근 수정 순"], ["mtime_asc", "오래된 순"], ["name_asc", "이름 ↑"], ["name_desc", "이름 ↓"],
  ["size_desc", "크기 큰 순"], ["size_asc", "크기 작은 순"],
];

function fxTime(t) {
  const d = new Date(t * 1000), p = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fxJoin(dir, name) { return (dir === "/" ? "" : dir) + "/" + name; }

function buildFileExplorer() {
  FX.rootSel = el("select");
  FX.crumb = el("span", { class: "fx-crumb mono" });
  FX.info = el("span", { class: "muted" });
  FX.sortSel = el("select", {}, ...FX_SORTS.map(([v, l]) => el("option", { value: v }, l)));
  FX.sortSel.value = FX.sort;
  FX.sortSel.onchange = () => { FX.sort = FX.sortSel.value; lsSet("fx.sort", FX.sort); fxRender(); };
  FX.rootSel.onchange = () => fxOpen(FX.rootSel.value);
  FX.allChk = el("input", { type: "checkbox", title: "전체 선택" });
  FX.allChk.onchange = () => {
    FX.sel.clear();
    if (FX.allChk.checked) for (const e of fxEntries()) if (!e.recording && !e.busy) FX.sel.add(e.name);
    fxRender();
  };
  FX.tbody = el("tbody");
  FX.btn = {
    up: el("button", { class: "small", onclick: () => FX.data && FX.data.parent && fxOpen(FX.data.parent) }, "⬆ 상위"),
    mkdir: el("button", { class: "small", onclick: fxMkdir }, "새 폴더"),
    rename: el("button", { class: "small", onclick: fxRename }, "이름 바꾸기"),
    move: el("button", { class: "small", onclick: fxMove }, "이동…"),
    del: el("button", { class: "small danger", onclick: fxDelete }, "삭제"),
    refresh: el("button", { class: "small", onclick: () => fxLoad() }, "새로고침"),
  };
  document.getElementById("filesBody").replaceChildren(
    el("div", { class: "row" }, el("span", { class: "lbl muted" }, "녹화 폴더"), FX.rootSel, FX.crumb,
      el("span", { class: "grow" }), FX.info),
    el("div", { class: "row", style: "margin-top:8px" }, FX.btn.up, FX.btn.mkdir, FX.btn.rename, FX.btn.move,
      FX.btn.del, FX.btn.refresh, el("span", { class: "grow" }), el("span", { class: "muted" }, "정렬"), FX.sortSel),
    el("div", { class: "fx-wrap" }, el("table", { class: "fx" },
      el("thead", {}, el("tr", {}, el("th", { style: "width:24px" }, FX.allChk),
        ...[["name", "이름"], ["size", "크기"], ["mtime", "수정 시각"]].map(([k, l]) => el("th", {
          onclick: () => {
            const cur = FX.sort.split("_");
            FX.sort = `${k}_${cur[0] === k && cur[1] === "asc" ? "desc" : "asc"}`;
            FX.sortSel.value = FX.sort; lsSet("fx.sort", FX.sort); fxRender();
          } }, l)), el("th", {}, "상태"))), FX.tbody)));
}

async function fxInit() {
  try {
    const roots = await api("GET", "/api/v1/files/roots");
    FX.rootSel.replaceChildren(...roots.map(r => el("option", { value: r.path },
      `${r.path}  (${r.channels.join(", ")})${r.exists ? "" : " — 없음"}`)));
    const saved = lsGet("fx.path", null);
    const root = roots.find(r => saved && (saved === r.path || saved.startsWith(r.path + "/"))) || roots[0];
    if (!root) { FX.tbody.replaceChildren(el("tr", {}, el("td", { colspan: 5, class: "muted" }, "설정된 녹화 폴더가 없습니다"))); return; }
    FX.rootSel.value = root.path;
    await fxOpen(saved && saved.startsWith(root.path) ? saved : root.path);
  } catch (e) { toast(`파일 탐색기: ${e.message}`, true); }
}

async function fxOpen(path) {
  FX.path = path; FX.sel.clear(); lsSet("fx.path", path);
  await fxLoad();
}

async function fxLoad() {
  if (!FX.path) return;
  try {
    FX.data = await api("GET", `/api/v1/files/list?path=${encodeURIComponent(FX.path)}`);
    FX.path = FX.data.path;
    const names = new Set(FX.data.entries.map(e => e.name));
    for (const n of [...FX.sel]) if (!names.has(n)) FX.sel.delete(n);
  } catch (e) {
    FX.data = null;
    FX.tbody.replaceChildren(el("tr", {}, el("td", { colspan: 5, class: "err" }, e.message)));
    if (FX.root !== FX.rootSel.value) { FX.root = FX.rootSel.value; }
    return;
  }
  fxRender();
}

function fxEntries() {
  if (!FX.data) return [];
  const [k, dir] = FX.sort.split("_"), m = dir === "asc" ? 1 : -1;
  const val = e => k === "name" ? e.name.toLowerCase() : e[k];
  return [...FX.data.entries].sort((a, b) => {
    if (a.type !== b.type) return a.type === "dir" ? -1 : 1;     // folders first
    return (val(a) > val(b) ? 1 : val(a) < val(b) ? -1 : 0) * m;
  });
}

function fxRender() {
  const d = FX.data;
  if (!d) return;
  // breadcrumb inside the root
  const rel = d.path.slice(d.root.length).split("/").filter(Boolean);
  const parts = [el("a", { href: "#", onclick: ev => { ev.preventDefault(); fxOpen(d.root); } }, d.root)];
  let acc = d.root;
  for (const p of rel) {
    acc = fxJoin(acc, p);
    const target = acc;
    parts.push(" / ", el("a", { href: "#", onclick: ev => { ev.preventDefault(); fxOpen(target); } }, p));
  }
  FX.crumb.replaceChildren(...parts);
  const files = d.entries.filter(e => e.type === "file");
  const recN = files.filter(e => e.recording).length;
  FX.info.textContent = `폴더 ${d.entries.length - files.length} · 파일 ${files.length} (${fmt.bytes(files.reduce((a, e) => a + e.size, 0))})`
    + (recN ? ` · 녹화중 ${recN}` : "") + (d.disk ? ` · 여유 ${fmt.bytes(d.disk.free)}` : "");

  const rows = fxEntries().map(e => {
    const locked = e.recording || e.busy;
    const chk = el("input", { type: "checkbox", disabled: locked || null, checked: FX.sel.has(e.name) || null });
    chk.onchange = () => { chk.checked ? FX.sel.add(e.name) : FX.sel.delete(e.name); fxButtons(); };
    const name = e.type === "dir"
      ? el("a", { href: "#", onclick: ev => { ev.preventDefault(); fxOpen(fxJoin(d.path, e.name)); } }, "📁 " + e.name)
      : el("span", {}, (e.recording ? "🔴 " : "🎞 ") + e.name);
    return el("tr", { class: (e.recording ? "rec " : "") + (FX.sel.has(e.name) ? "sel" : ""), title: e.name },
      el("td", {}, chk), el("td", { class: "nm" }, name),
      el("td", { class: "mono num" }, e.type === "dir" ? "" : fmt.bytes(e.size)),
      el("td", { class: "mono" }, fxTime(e.mtime)),
      el("td", {}, e.recording ? el("span", { class: "fx-rec" }, "● 녹화중")
        : e.busy ? el("span", { class: "fx-busy" }, "전송중") : ""));
  });
  FX.tbody.replaceChildren(...rows);
  if (!rows.length) FX.tbody.append(el("tr", {}, el("td", { colspan: 5, class: "muted" }, "(비어 있음)")));
  fxButtons();
}

function fxButtons() {
  const n = FX.sel.size;
  FX.btn.up.disabled = !FX.data || !FX.data.parent;
  FX.btn.rename.disabled = n !== 1;
  FX.btn.move.disabled = n === 0;
  FX.btn.del.disabled = n === 0;
  const selectable = FX.data ? FX.data.entries.filter(e => !e.recording && !e.busy).length : 0;
  FX.allChk.checked = n > 0 && n === selectable;
}

function fxReport(results, verb) {
  const bad = results.filter(r => !r.ok);
  if (bad.length) toast(`${verb} 실패 ${bad.length}건: ${bad.map(r => r.error).join(" / ")}`, true);
  else toast(`${verb} 완료 (${results.length}건)`);
}

async function fxMkdir() {
  const name = prompt("새 폴더 이름");
  if (!name) return;
  try { await api("POST", "/api/v1/files/mkdir", { path: FX.path, name }); await fxLoad(); toast(`폴더 생성: ${name}`); }
  catch (e) { toast(e.message, true); }
}

async function fxRename() {
  const [old] = [...FX.sel];
  const name = prompt("새 이름", old);
  if (!name || name === old) return;
  try {
    await api("POST", "/api/v1/files/rename", { path: fxJoin(FX.path, old), new_name: name });
    FX.sel.clear(); await fxLoad(); toast(`이름 변경: ${old} → ${name}`);
  } catch (e) { toast(e.message, true); }
}

async function fxDelete() {
  const names = [...FX.sel];
  if (!confirm(`${names.length}개 항목을 삭제할까요? 되돌릴 수 없습니다.\n\n${names.slice(0, 10).join("\n")}${names.length > 10 ? "\n…" : ""}`)) return;
  try {
    const r = await api("POST", "/api/v1/files/delete", { paths: names.map(n => fxJoin(FX.path, n)) });
    FX.sel.clear(); await fxLoad(); fxReport(r.results, "삭제");
  } catch (e) { toast(e.message, true); }
}

// folder picker limited to the current recording folder
function fxMove() {
  const names = [...FX.sel];
  const root = FX.data.root;
  const cur = el("div", { class: "mono" });
  const list = el("div", { style: "display:grid;gap:2px;max-height:45vh;overflow:auto" });
  let here = FX.path;
  const load = async (p) => {
    try {
      const r = await api("GET", `/api/v1/files/list?path=${encodeURIComponent(p)}`);
      here = r.path; cur.textContent = r.path; list.replaceChildren();
      if (r.parent) list.append(el("button", { class: "small", style: "text-align:left", onclick: () => load(r.parent) }, "⬆ .."));
      for (const e of r.entries.filter(x => x.type === "dir").sort((a, b) => a.name.localeCompare(b.name))) {
        const full = fxJoin(r.path, e.name);
        const self = r.path === FX.path && names.includes(e.name);
        list.append(el("button", { class: "small", style: "text-align:left", disabled: self || null,
          onclick: () => load(full) }, "📁 " + e.name + (self ? " (이동 대상)" : "")));
      }
    } catch (e) { toast(e.message, true); }
  };
  modal(`이동 — ${names.length}개 항목`, el("div", { style: "display:grid;gap:8px" },
    el("div", { class: "muted" }, `옮길 폴더를 고르세요 (${root} 안에서만, 같은 디스크)`), cur, list), [
    { label: "취소" },
    { label: "여기로 이동", cls: "primary", action: async () => {
      if (here === FX.path) { toast("같은 폴더입니다", true); return true; }
      try {
        const r = await api("POST", "/api/v1/files/move", { paths: names.map(n => fxJoin(FX.path, n)), dest: here });
        FX.sel.clear(); await fxLoad(); fxReport(r.results, "이동");
      } catch (e) { toast(e.message, true); return true; }
    } }]);
  load(root === FX.path ? root : FX.path);
}

// refresh every 2 s while the panel is open and the tab is visible (recording marks, sizes)
function fxAutoRefresh(panel) {
  clearInterval(FX.timer);
  FX.timer = setInterval(() => {
    if (!document.hidden && !panel.classList.contains("collapsed") && !document.querySelector(".modal-bg")) fxLoad();
  }, 2000);
}
