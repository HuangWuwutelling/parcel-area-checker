// 界面主逻辑：导入矢量 → 导入 Excel → 核对 → 导出，以及结果表、搜索、设置

import { ApiError, api, exportDownloadUrl, notifyPageClosed, token, upload } from "./api.js";
import { ParcelMap, PARCEL_STYLE, POINT_COLOR } from "./map.js";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const AREA_COLUMNS = [
  { key: "code", label: "地块编码", text: true },
  { key: "name", label: "地块名称", text: true },
  { key: "excel_area", label: "Excel 面积(㎡)", num: true },
  { key: "vector_area", label: "矢量面积(㎡)", num: true },
  { key: "part_count", label: "分块数", num: true, digits: 0 },
  { key: "diff_area", label: "差异面积(㎡)", num: true },
  { key: "diff_ratio", label: "差异比", num: true, pct: true },
  { key: "status", label: "状态", status: true },
  { key: "duplicate", label: "重复", text: true },
  { key: "notes", label: "备注", notes: true },
];
const POINT_COLUMNS = [
  { key: "code", label: "地块编码", text: true },
  { key: "name", label: "地块名称", text: true },
  { key: "excel_row", label: "Excel 行号", num: true, digits: 0 },
  { key: "lon", label: "经度", num: true, digits: 6 },
  { key: "lat", label: "纬度", num: true, digits: 6 },
  { key: "status", label: "落区结果", status: true },
  { key: "distance_m", label: "到边界距离(m)", num: true },
  { key: "other_codes", label: "落入的地块编码", text: true },
  { key: "notes", label: "备注", notes: true },
];
const STATUS_SLUG = {
  "正常": "ok", "区内": "ok",
  "超阈值": "over", "区外": "over", "落入其他地块": "over",
  "仅Excel有": "excel",
  "仅矢量有": "vector", "无坐标": "vector",
  "无法比较": "nocompare", "无矢量边界": "nocompare",
  "编码异常": "badcode", "坐标异常": "badcode",
  "几何异常": "badgeom",
};
const AREA_CHIPS = [
  { key: "excel", label: "与 Excel 有关" },
  { key: "all", label: "全部" },
  { key: "dup", label: "重复" },
  { key: "超阈值" }, { key: "几何异常" }, { key: "仅Excel有" }, { key: "无法比较" }, { key: "编码异常" },
  { key: "正常" }, { key: "仅矢量有" },
];
const POINT_CHIPS = [
  { key: "all", label: "全部" },
  { key: "落入其他地块" }, { key: "区外" }, { key: "坐标异常" }, { key: "无矢量边界" }, { key: "区内" }, { key: "无坐标" }, { key: "编码异常" },
];
const VECTOR_EXTENSIONS = new Set([
  ".zip", ".shp", ".dbf", ".shx", ".prj", ".cpg", ".sbn", ".sbx", ".qix", ".atx", ".xml", ".mmx",
  ".gdbtable", ".gdbtablx", ".gdbindexes", ".spx",          // GDB 文件夹里的文件：全选拖进来也认，服务端会归拢
]);
const GDB_SYSTEM_FILES = new Set(["gdb", "timestamps"]);   // GDB 里没有后缀的两个系统文件
const PAGE_SIZE = 100;
const SEARCH_LIMIT = 30;          // 搜索下拉里最多列几条
const HEARTBEAT_MS = 30_000;      // 页面开着时多久向服务端报一次到
const PAGE_KEY = "dkcheck.page-id";   // sessionStorage 里的页面标识，刷新页面时不变
// 没点表头排序时的先后：需要关注的在前，正常的在后
const AREA_ORDER = { "超阈值": 0, "几何异常": 1, "无法比较": 2, "编码异常": 3, "仅Excel有": 4, "仅矢量有": 5, "正常": 6 };
const POINT_ORDER = { "落入其他地块": 0, "区外": 1, "坐标异常": 2, "编码异常": 3, "无矢量边界": 4, "无坐标": 5, "区内": 6 };

const state = {
  settings: null,
  presets: [],
  specs: [],
  uploadWarnings: [],
  selections: new Map(),     // 图层 id → { enabled, code_source, code_field, suggestion }
  vector: null,              // 服务端的矢量摘要
  geojson: null,
  codeIndex: [],             // [{ code, name, hasParcel }] 供搜索
  excelMeta: null,
  inspect: null,
  excel: null,               // 服务端的 Excel 摘要
  result: null,
  exported: null,             // 导出文件的保存路径
  statusByCode: new Map(),
  tab: "area",
  chip: "excel",
  text: "",
  sort: null,                // { key, dir }
  page: 0,
  selectedKey: null,
};
let map = null;
let toastTimer = null;

// ---------- 小工具 ----------

/** 每个页签的默认筛选：面积比对默认看跟台账有关的行，落区页签看全部。 */
function defaultChip(tab) {
  return tab === "area" ? "excel" : "all";
}

/** 这个页面的标识。刷新页面时 sessionStorage 还在（同一个页面），新开窗口时是空的。
    服务端靠它分辨"刷新"和"新开窗口"：刷新不该把已经导入的数据清掉。 */
function pageId() {
  try {
    let id = sessionStorage.getItem(PAGE_KEY);
    if (!id) {
      id = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
      sessionStorage.setItem(PAGE_KEY, id);
    }
    return id;
  } catch (_) {
    return "";        // 隐私模式存不了：跟以前一样，每次都当新页面
  }
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

function fmtNum(value, digits = 2) {
  if (value == null || Number.isNaN(Number(value))) return "";
  return Number(value).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function fmtPct(value) {
  if (value == null || Number.isNaN(Number(value))) return "";
  const percent = Number(value) * 100;
  return `${percent > 0 ? "+" : ""}${percent.toFixed(2)}%`;
}

function toast(message, { error = false, sticky = false, seconds = 5 } = {}) {
  const box = $("#toast");
  box.textContent = message;
  box.className = `toast${error ? " error" : ""}`;
  box.hidden = false;
  clearTimeout(toastTimer);
  if (!sticky) toastTimer = setTimeout(() => { box.hidden = true; }, seconds * 1000);
}

/** 左栏比较长：一步做完后把它滚到下一步的面板。 */
function scrollToPanel(id) {
  const panel = document.getElementById(id);
  if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
}

function fatal(message) {
  const box = $("#fatal");
  box.textContent = message;
  box.hidden = false;
}

function confirmDialog(title, text, okLabel = "确定") {
  return new Promise((resolve) => {
    const dialog = $("#confirm-dialog");
    $("#confirm-title").textContent = title;
    $("#confirm-text").textContent = text;
    $("#confirm-ok").textContent = okLabel;
    const done = (answer) => {
      dialog.close();
      resolve(answer);
    };
    $("#confirm-ok").onclick = () => done(true);
    $("#confirm-cancel").onclick = () => done(false);
    dialog.oncancel = () => resolve(false);
    dialog.showModal();
  });
}

function setSteps() {
  const done = { 1: !!state.vector, 2: !!state.excel, 3: !!state.result, 4: !!state.exported };
  let active = 0;                       // 0 表示四步都做完了
  if (!state.exported) {
    active = 1;
    if (state.result) active = 4;
    else if (state.excel) active = 3;
    else if (state.vector) active = 2;
  }
  $$("#steps li").forEach((li) => {
    const step = Number(li.dataset.step);
    li.classList.toggle("done", done[step]);
    li.classList.toggle("active", step === active);
  });
}

function updateButtons() {
  const anyEnabled = [...state.selections.values()].some((sel) => sel.enabled);
  $("#btn-load-vector").disabled = !anyEnabled;
  $("#btn-check").disabled = !(state.vector && state.excel);
  $("#btn-export").disabled = !state.result;
  $("#btn-export-download").hidden = !state.result;
}

// ---------- 初始化 ----------

async function init() {
  if (!token) {
    fatal("这个页面缺少访问令牌。\n请关闭这个窗口，重新双击“地块面积核对工具.exe”。");
    return;
  }
  try {
    // 先拿到设置（地图要用影像地址），再建地图
    const payload = await api("/api/state");
    state.settings = payload.settings;
    state.presets = payload.manual_crs_presets || [];
    map = new ParcelMap($("#map"), state.settings, {
      onSelect: onMapSelect,
      onImageryError: () => toast("影像加载失败：请检查电脑能不能上网，或到“设置”里修改影像地址。", { error: true, seconds: 9 }),
    });
    // 新打开的页面从干净的状态开始（程序已在运行时再次双击，就是这种情况）。
    // 带页面标识：刷新页面时标识没变，服务端就不清数据——不然按一下 F5 前面导的都没了
    await api("/api/reset", { method: "POST", json: { page_id: pageId() } });
    await syncState();
  } catch (err) {
    fatal(`无法连接本地服务。\n${err.message}`);
    return;
  }
  $("#threshold").value = Number((state.settings.threshold * 100).toFixed(2));
  bindVector();
  bindExcel();
  bindCheck();
  bindResults();
  bindSearch();
  bindSettings();
  $("#btn-exit").addEventListener("click", exitApp);
  window.addEventListener("pagehide", notifyPageClosed);
  window.addEventListener("beforeunload", preventClose);
  // 浏览器不一定发得出“页面已关闭”的通知。页面开着时定期报一次到，
  // 服务端发现长时间没有动静就自己退出，不会在后台留下进程。
  const reportAlive = () => { api("/api/ping").catch(() => {}); };
  setInterval(reportAlive, HEARTBEAT_MS);
  window.addEventListener("visibilitychange", () => { if (!document.hidden) reportAlive(); });   // 切回窗口马上报一次
}

/** 从服务端取回当前状态，让界面和服务端保持一致。 */
async function syncState() {
  const payload = await api("/api/state");
  state.settings = payload.settings;
  state.presets = payload.manual_crs_presets || [];
  state.vector = payload.vector.loaded ? payload.vector : null;
  state.excel = payload.excel.loaded ? payload.excel : null;
  state.result = payload.result || null;
  if (state.vector) {
    if (!state.geojson) {
      state.geojson = await fetchGeojson();
      map.setParcels(state.geojson);
      map.fitAll();
      buildCodeIndex();
    }
  } else {
    state.geojson = null;
    map.setParcels({ type: "FeatureCollection", features: [] });
    state.codeIndex = [];
  }
  $("#map-hint").hidden = !!state.vector;
  $("#legend").hidden = !state.vector;
  renderVectorSummary();
  renderExcelSummary();
  applyResult();
  updateButtons();
  setSteps();
}

async function fetchGeojson() {
  const response = await fetch("/api/vector/geojson", { cache: "no-store", headers: { "X-App-Token": token } });
  if (!response.ok) throw new ApiError("读取地图数据失败", response.status);
  return response.json();
}

function buildCodeIndex() {
  const index = [];
  const seen = new Set();
  for (const feature of state.geojson.features) {
    const code = feature.properties.c;
    if (code && !seen.has(code)) {
      seen.add(code);
      index.push({ code, name: feature.properties.n || "", hasParcel: true });
    }
  }
  if (state.result) {
    for (const row of state.result.area_rows) {
      if (row.code && !seen.has(row.code)) {
        seen.add(row.code);
        index.push({ code: row.code, name: row.name || "", hasParcel: false });
      }
    }
  }
  index.sort((a, b) => a.code.localeCompare(b.code));
  state.codeIndex = index;
}

// ---------- ① 矢量 ----------

function bindVector() {
  const drop = $("#vector-drop");
  $("#pick-files").addEventListener("click", () => $("#vector-files").click());
  $("#pick-dir").addEventListener("click", () => $("#vector-dir").click());
  $("#vector-files").addEventListener("change", (event) => {
    uploadVector([...event.target.files].map((file) => ({ path: file.name, file })));
    event.target.value = "";
  });
  $("#vector-dir").addEventListener("change", (event) => {
    uploadVector([...event.target.files].map((file) => ({ path: file.webkitRelativePath || file.name, file })));
    event.target.value = "";
  });
  for (const name of ["dragenter", "dragover"]) {
    drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.add("dragover"); });
  }
  for (const name of ["dragleave", "drop"]) {
    drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.remove("dragover"); });
  }
  drop.addEventListener("drop", (event) => {
    collectEntries(event.dataTransfer).then(uploadVector);
  });
  $("#layer-list").addEventListener("change", onLayerChange);
  $("#layer-list").addEventListener("click", onLayerClick);
  $("#btn-load-vector").addEventListener("click", loadVector);
  $("#btn-clear-vector").addEventListener("click", clearAll);
}

function isVectorEntry(path) {
  const lower = path.toLowerCase();
  if (/[\\/][^\\/]+\.gdb[\\/]/.test(lower)) return true;
  if (GDB_SYSTEM_FILES.has(lower.slice(lower.lastIndexOf("/") + 1))) return true;
  const dot = lower.lastIndexOf(".");
  return dot >= 0 && VECTOR_EXTENSIONS.has(lower.slice(dot));
}

/** 把拖进来的文件和文件夹整理成 [{path, file}]，path 保留文件夹结构。 */
async function collectEntries(dataTransfer) {
  const items = dataTransfer ? [...dataTransfer.items] : [];
  const entries = items.filter((item) => item.kind === "file").map((item) => (item.webkitGetAsEntry ? item.webkitGetAsEntry() : null));
  if (entries.some(Boolean)) {
    const out = [];
    for (const entry of entries) {
      if (entry) await walkEntry(entry, "", out);
    }
    return out;
  }
  return [...(dataTransfer ? dataTransfer.files : [])].map((file) => ({ path: file.webkitRelativePath || file.name, file }));
}

function walkEntry(entry, prefix, out) {
  return new Promise((resolve, reject) => {
    if (entry.isFile) {
      entry.file((file) => {
        out.push({ path: prefix + entry.name, file });
        resolve();
      }, reject);
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      const readBatch = () => reader.readEntries(async (children) => {
        // readEntries 每次最多返回 100 项，要反复读到空为止
        if (!children.length) {
          resolve();
          return;
        }
        try {
          for (const child of children) await walkEntry(child, `${prefix}${entry.name}/`, out);
        } catch (err) {
          reject(err);
          return;
        }
        readBatch();
      }, reject);
      readBatch();
    } else {
      resolve();
    }
  });
}

async function uploadVector(entries) {
  const picked = entries.filter((entry) => isVectorEntry(entry.path));
  if (!picked.length) {
    toast("没有找到可用的矢量文件。支持 zip、shp（连同同名的 .dbf、.shx、.prj）和 .gdb 文件夹。", { error: true });
    return;
  }
  const box = $("#vector-progress");
  const bar = $(".bar", box);
  const label = $(".progress-label", box);
  box.hidden = false;
  label.textContent = `上传中（${picked.length} 个文件）`;
  try {
    const ratioText = (ratio) => `${Math.round(ratio * 100)}%`;
    const body = await upload("/api/vector/upload", picked, (ratio) => bar.style.setProperty("--pct", ratioText(ratio)));
    label.textContent = "解析图层…";
    await new Promise((resolve) => setTimeout(resolve, 20));
    state.specs = body.specs;
    state.uploadWarnings = body.warnings || [];
    state.geojson = null;
    await syncState();
    renderLayers();
    toast(`已导入 ${body.specs.length} 个图层，请确认每个图层的坐标系和地块编码字段。`);
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
  } finally {
    box.hidden = true;
    bar.style.setProperty("--pct", "0%");
  }
}

function defaultSelection(spec) {
  const useField = !!spec.code_field;
  const useFilename = !useField && !!spec.file_code;
  return {
    enabled: spec.readable && spec.is_polygon && (useField || useFilename),
    code_source: useField ? "field" : "filename",
    code_field: spec.code_field || (spec.fields[0] ? spec.fields[0].name : ""),
    suggestion: null,
  };
}

function renderLayers() {
  const list = $("#layer-list");
  const notice = $("#vector-notice");
  const warnings = state.uploadWarnings || [];
  if (warnings.length) {
    notice.innerHTML = `<b>有文件没能处理：</b><ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
    notice.hidden = false;
  } else {
    notice.hidden = true;
  }
  if (!state.specs.length) {
    list.innerHTML = "";
    updateButtons();
    return;
  }
  const live = new Set(state.specs.map((spec) => spec.id));
  for (const id of [...state.selections.keys()]) {
    if (!live.has(id)) state.selections.delete(id);
  }
  list.innerHTML = state.specs.map((spec, index) => {
    if (!state.selections.has(spec.id)) state.selections.set(spec.id, defaultSelection(spec));
    return layerCardHtml(spec, index);
  }).join("");
  $("#btn-clear-vector").hidden = false;
  updateButtons();
}

function layerCardHtml(spec, index) {
  const sel = state.selections.get(spec.id);
  const classes = ["layer-card", spec.readable ? "" : "unreadable", sel.enabled ? "" : "off"].join(" ");
  const lines = [`<div class="${classes}" data-index="${index}">`];
  lines.push(
    `<div class="layer-title">
      <input type="checkbox" data-act="enabled" ${sel.enabled ? "checked" : ""} ${spec.readable && spec.is_polygon ? "" : "disabled"}>
      <span class="badge">${spec.format === "File GDB" ? "GDB" : "shp"}</span>
      <span class="name">${esc(spec.name)}</span>
    </div>`,
  );
  const meta = [`${spec.features} 个要素`, spec.geometry_type || "未知几何"];
  if (spec.code_candidates && spec.code_candidates.length) {
    const best = spec.code_candidates[0];
    meta.push(`编码字段 ${esc(best.field)}（${Math.round(best.ratio * 100)}% 是 13 位数字）`);
  } else if (spec.file_code) {
    meta.push("属性表里没有编码字段，文件名里带编码");
  }
  lines.push(`<div class="layer-meta">${meta.map(esc).join(" · ")}</div>`);
  // 载入之后才知道这个图层有没有几何有问题的要素，提示由 updateLayerProblems 就地填
  lines.push(`<div class="warn-text" data-role="layer-problem" hidden></div>`);

  const crs = spec.crs || {};
  lines.push(`<div class="layer-meta">坐标系：<b>${esc(crs.label)}</b></div>`);
  for (const note of crs.notes || []) lines.push(`<div class="warn-text">${esc(note)}</div>`);
  if (crs.unknown) {
    const suggestions = crs.suggestions || [];
    if (suggestions.length) {
      lines.push(`<div class="chips small"><span class="hint">按坐标数值建议：</span>${suggestions.map((suggestion, i) => (
        `<button type="button" class="chip ${sel.suggestion === suggestion ? "active" : ""}" data-act="crs-suggest"
              data-index="${index}" data-suggestion="${i}" ${suggestion.type ? "" : "disabled"} title="${esc(suggestion.reason)}">${esc(suggestion.label)}</button>`
      )).join("")}</div>`);
    }
  }
  if (spec.readable) {
    lines.push(
      `<details class="manual" ${crs.unknown ? "open" : ""}>
        <summary>${crs.unknown ? "手动指定坐标系" : "手动修改坐标系"}</summary>
        <div class="crs-row">
          <select data-act="crs-preset" data-index="${index}">
            <option value="auto">不手动指定</option>
            ${state.presets.map((preset, i) => `<option value="${i}">${esc(preset.label)}</option>`).join("")}
          </select>
          <input type="number" data-act="crs-zone" data-index="${index}" placeholder="带号" hidden>
          <input type="text" data-act="crs-code" data-index="${index}" placeholder="EPSG 码，如 4526" spellcheck="false" hidden>
        </div>
      </details>`,
    );
  }
  if (spec.readable && spec.is_polygon) {
    const names = spec.fields.map((field) => field.name);
    const score = Object.fromEntries((spec.code_candidates || []).map((c) => [c.field, c.score]));
    const options = [...new Set([sel.code_field, ...(spec.code_candidates || []).map((c) => c.field), ...names].filter(Boolean))];
    const byFilename = sel.code_source === "filename" && spec.file_code;
    lines.push(`<div class="layer-row"><span class="hint">地块编码取自</span>`);
    lines.push(`<label><input type="radio" name="source-${index}" value="field" data-act="code-source" ${byFilename ? "" : "checked"}> 属性字段</label>`);
    lines.push(`<select data-act="code-field" data-index="${index}" ${byFilename ? "disabled" : ""}>${options.map((name) => (
      `<option value="${esc(name)}" ${sel.code_field === name ? "selected" : ""}>${esc(name)}${score[name] >= 100 ? " ★" : ""}</option>`
    )).join("")}</select>`);
    if (spec.file_code) {
      lines.push(`<label><input type="radio" name="source-${index}" value="filename" data-act="code-source" ${byFilename ? "checked" : ""}> 文件名里的编码</label>`);
      lines.push(`<span class="hint code">${esc(spec.file_code)}</span>`);
    }
    lines.push(`</div>`);
  }
  for (const warning of spec.warnings || []) {
    lines.push(`<div class="${spec.readable ? "warn-text" : "err-text"}">${esc(warning)}</div>`);
  }
  lines.push("</div>");
  return lines.join("");
}

function selectionOf(element) {
  const card = element.closest(".layer-card");
  const spec = state.specs[Number(card.dataset.index)];
  return { spec, sel: state.selections.get(spec.id) };
}

function onLayerChange(event) {
  const element = event.target;
  const act = element.dataset.act;
  if (!act) return;
  const { spec, sel } = selectionOf(element);
  if (act === "enabled") {
    sel.enabled = element.checked;
    element.closest(".layer-card").classList.toggle("off", !sel.enabled);
    updateButtons();
  } else if (act === "code-source") {
    sel.code_source = element.value;
    renderLayers();
  } else if (act === "code-field") {
    sel.code_field = element.value;
  } else if (act === "crs-preset") {
    const card = element.closest(".layer-card");
    const preset = element.value === "auto" ? null : state.presets[Number(element.value)];
    $('[data-act="crs-zone"]', card).hidden = !(preset && preset.need_zone);
    $('[data-act="crs-code"]', card).hidden = !(preset && preset.type === "epsg");
  }
}

function onLayerClick(event) {
  const element = event.target.closest("[data-act='crs-suggest']");
  if (!element) return;
  const { sel } = selectionOf(element);
  const suggestion = state.specs[Number(element.dataset.index)].crs.suggestions[Number(element.dataset.suggestion)];
  sel.suggestion = sel.suggestion === suggestion ? null : suggestion;
  renderLayers();
}

/** 从图层卡片里读出手动指定的坐标系。 */
function crsChoiceOf(index) {
  const card = $(`#layer-list .layer-card[data-index="${index}"]`);
  const spec = state.specs[index];
  const sel = state.selections.get(spec.id);
  const select = $('[data-act="crs-preset"]', card);
  const preset = select && select.value !== "auto" ? state.presets[Number(select.value)] : null;
  if (!preset) {
    if (!sel.suggestion || !sel.suggestion.type) return null;
    const { type, zone, prefixed, code } = sel.suggestion;
    return { type, ...(zone != null ? { zone } : {}), ...(prefixed != null ? { prefixed } : {}), ...(code != null ? { code } : {}) };
  }
  const choice = { type: preset.type };
  if (preset.type === "epsg") {
    const code = $('[data-act="crs-code"]', card).value.trim();
    if (!/^\d+$/.test(code)) throw new ApiError(`${spec.name}：请填写 EPSG 码（纯数字），或者把坐标系改回“不手动指定”。`);
    choice.code = code;
  } else if (preset.need_zone) {
    const zone = Number($('[data-act="crs-zone"]', card).value);
    if (!Number.isInteger(zone) || zone < preset.zone_min || zone > preset.zone_max) {
      throw new ApiError(`${spec.name}：带号应是 ${preset.zone_min}–${preset.zone_max} 之间的整数。`);
    }
    choice.zone = zone;
    choice.prefixed = !!preset.prefixed;
  }
  return choice;
}

async function loadVector() {
  const layers = [];
  try {
    state.specs.forEach((spec, index) => {
      const sel = state.selections.get(spec.id);
      if (!sel || !sel.enabled) return;
      layers.push({
        id: spec.id,
        code_source: sel.code_source,
        code_field: sel.code_source === "field" ? sel.code_field : null,
        crs: crsChoiceOf(index),
      });
    });
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
    return;
  }
  const button = $("#btn-load-vector");
  button.disabled = true;
  toast("正在读取矢量数据并计算面积…", { sticky: true });
  try {
    await api("/api/vector/load", { method: "POST", json: { layers } });
    state.geojson = null;
    await syncState();
    toast("矢量数据已载入。");
    scrollToPanel("panel-excel");
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
  } finally {
    button.disabled = false;
    updateButtons();
  }
}

/** 载入之后才知道每个图层有没有几何有问题的要素，就地更新图层卡片上的提示。
 *  不重建整张卡片，免得把用户手选的坐标系冲掉。 */
function updateLayerProblems() {
  const loaded = state.vector && state.vector.layers ? state.vector.layers : [];
  for (const card of $$("#layer-list .layer-card")) {
    const spec = state.specs[Number(card.dataset.index)];
    const info = spec ? loaded.find((layer) => layer.id === spec.id) : null;
    const box = $('[data-role="layer-problem"]', card);
    if (!box) continue;
    const parts = [];
    if (info && info.invalid) parts.push(`这个图层有 ${info.invalid} 个要素的几何无效（自相交等），未计算面积，请修正源数据`);
    if (info && info.empty) parts.push(`这个图层有 ${info.empty} 个要素没有几何`);
    box.textContent = parts.join("；");
    box.hidden = !parts.length;
  }
}

function renderVectorSummary() {
  const box = $("#vector-summary");
  const status = $("#vector-state");
  if (!state.vector) {
    box.hidden = true;
    status.textContent = "";
    updateLayerProblems();
    return;
  }
  const v = state.vector;
  const parts = [
    `${v.layers.length} 个图层，${v.stats.features} 个要素`,
    `${v.n_parcels} 个地块（编码合法）`,
    v.n_multi_part ? `其中 ${v.n_multi_part} 个有分块` : "",
    v.n_duplicate ? `${v.n_duplicate} 个地块的编码有重复，只计算一次` : "",
    v.n_dup_self ? `${v.n_dup_self} 个要素里两块重叠` : "",
    v.n_dup_cross ? `${v.n_dup_cross} 对地块的边界重合（编码不同）` : "",
    v.n_bad ? `${v.n_bad} 组要素编码异常` : "",
    v.stats.invalid ? `${v.stats.invalid} 个要素几何无效，未计算面积` : "",
    v.prefixes.length ? `编码前 4 位：${v.prefixes.join("、")}` : "",
  ].filter(Boolean);
  box.textContent = parts.join("；");
  box.hidden = false;
  status.textContent = `已载入 ${v.n_parcels} 个地块`;
  updateLayerProblems();
  renderLegend();
}

/** 地图左下角的图例：核对前只有地块，核对后加上经纬度点（只列出现过的结果）。 */
function renderLegend() {
  const legend = $("#legend");
  const item = (style, label, dot = false) => (
    `<span><i class="${dot ? "dot" : ""}" style="border-color:${style.color};background:${(style.fillColor || style.color)}${dot ? "" : "44"}"></i>${label}</span>`
  );
  let items;
  if (!state.result) {
    items = [item(PARCEL_NONE, "地块（未核对）")];
  } else {
    items = [
      item(PARCEL_STYLE["正常"], "地块：正常"), item(PARCEL_STYLE["超阈值"], "地块：超阈值"),
      item(PARCEL_STYLE["几何异常"], "地块：几何异常"), item(PARCEL_STYLE["仅矢量有"], "地块：仅矢量有"),
    ];
    const counts = state.result.stats.point_status;
    for (const status of ["区内", "区外", "落入其他地块", "无矢量边界", "坐标异常"]) {
      if (counts[status]) items.push(item({ color: POINT_COLOR[status] }, `点：${status}`, true));
    }
  }
  legend.innerHTML = items.join("");
}

async function clearAll() {
  const ok = await confirmDialog("清空全部数据", "将清空已导入的矢量、Excel 和核对结果（不影响已导出的文件）。确定吗？", "清空");
  if (!ok) return;
  try {
    await api("/api/reset", { method: "POST", json: {} });
    state.specs = [];
    state.selections.clear();
    state.uploadWarnings = [];
    state.geojson = null;
    state.excelMeta = null;
    state.inspect = null;
    renderLayers();
    $("#excel-form").hidden = true;
    $("#excel-drop").hidden = false;
    await syncState();
    renderResults();
  } catch (err) {
    toast(err.message, { error: true });
  }
}

// ---------- ② Excel ----------

function bindExcel() {
  const drop = $("#excel-drop");
  $("#pick-excel").addEventListener("click", () => $("#excel-file").click());
  $("#excel-file").addEventListener("change", (event) => {
    if (event.target.files[0]) uploadExcel(event.target.files[0]);
    event.target.value = "";
  });
  for (const name of ["dragenter", "dragover"]) {
    drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.add("dragover"); });
  }
  for (const name of ["dragleave", "drop"]) {
    drop.addEventListener(name, (event) => { event.preventDefault(); drop.classList.remove("dragover"); });
  }
  drop.addEventListener("drop", (event) => {
    const file = event.dataTransfer.files[0];
    if (file) uploadExcel(file);
  });
  $("#excel-sheet").addEventListener("change", inspectSheet);
  $("#btn-load-excel").addEventListener("click", loadExcel);
  $("#btn-clear-excel").addEventListener("click", () => {
    $("#excel-form").hidden = true;
    $("#excel-drop").hidden = false;
  });
}

async function uploadExcel(file) {
  toast("正在读取表格…", { sticky: true });
  try {
    state.excelMeta = await upload("/api/excel/upload", [{ path: file.name, file }]);
    await syncState();
    const select = $("#excel-sheet");
    select.innerHTML = state.excelMeta.sheets.map((sheet) => (
      `<option value="${esc(sheet.name)}" ${sheet.rows === 0 ? "disabled" : ""}>${esc(sheet.name)}${sheet.rows === 0 ? "（空）" : `（${sheet.rows} 行）`}</option>`
    )).join("");
    const first = state.excelMeta.sheets.find((sheet) => sheet.rows > 0);
    if (!first) {
      toast("这个文件里的工作表都是空的。", { error: true, sticky: true });
      return;
    }
    select.value = first.name;
    $("#excel-drop").hidden = true;
    $("#excel-form").hidden = false;
    scrollToPanel("panel-excel");
    if (await inspectSheet()) toast("请确认每一列对应的内容，没问题就点“使用这个工作表”。", { seconds: 4 });
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
  }
}

async function inspectSheet() {
  const sheet = $("#excel-sheet").value;
  try {
    state.inspect = await api("/api/excel/inspect", { method: "POST", json: { sheet } });
    renderInspect();
    return true;
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
    return false;
  }
}

function renderInspect() {
  const body = state.inspect;
  const columns = body.columns;
  for (const select of $$("#excel-form select[data-role]")) {
    const role = select.dataset.role;
    select.innerHTML = [
      `<option value="">（不使用）</option>`,
      ...columns.map((column) => `<option value="${esc(column)}" ${body.guess[role] === column ? "selected" : ""}>${esc(column)}</option>`),
    ].join("");
  }
  const notice = $("#excel-notice");
  notice.innerHTML = [`共 ${body.n_rows} 行数据。`, ...(body.guess.notes || [])].map((line) => `<div>${esc(line)}</div>`).join("");
  notice.className = `notice${body.guess.notes && body.guess.notes.length ? " warn" : ""}`;
  notice.hidden = false;
  const preview = body.preview.slice(0, 8);
  $("#excel-preview").innerHTML = `<table><thead><tr>${columns.map((column) => `<th class="no-sort">${esc(column)}</th>`).join("")}</tr></thead><tbody>${
    preview.map((row) => `<tr>${columns.map((column) => `<td><div class="clip" title="${esc(row[column] ?? "")}">${esc(row[column] ?? "")}</div></td>`).join("")}</tr>`).join("")
  }</tbody></table>`;
}

async function loadExcel() {
  const mapping = {};
  for (const select of $$("#excel-form select[data-role]")) {
    if (select.value) mapping[select.dataset.role] = select.value;
  }
  if (!mapping.code) {
    toast("请选择“地块编码”对应哪一列。", { error: true });
    return;
  }
  if (!mapping.area) {
    toast("请选择“面积”对应哪一列。", { error: true });
    return;
  }
  try {
    await api("/api/excel/load", { method: "POST", json: { sheet: $("#excel-sheet").value, mapping } });
    await syncState();
    toast("Excel 已载入，可以开始核对了。");
    scrollToPanel("panel-check");
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
  }
}

function renderExcelSummary() {
  const box = $("#excel-summary");
  const status = $("#excel-state");
  if (!state.excel) {
    box.hidden = true;
    status.textContent = "";
    return;
  }
  const e = state.excel;
  const parts = [
    `${e.filename} · 工作表 ${e.sheet}`,
    `${e.n_rows} 行，${e.n_valid_codes} 行编码合法`,
    e.n_dup_codes ? `${e.n_dup_codes} 个编码重复` : "",
    `面积有值 ${e.n_with_area} 行`,
    `经纬度齐全 ${e.n_with_coords} 行`,
    e.prefixes.length ? `编码前 4 位：${e.prefixes.join("、")}` : "",
  ].filter(Boolean);
  box.textContent = parts.join("；");
  box.hidden = false;
  status.textContent = `已载入 ${e.n_rows} 行`;
}

// ---------- ③ 核对 ----------

function bindCheck() {
  $("#btn-check").addEventListener("click", runCheck);
}

async function runCheck() {
  const threshold = Number($("#threshold").value);
  if (!Number.isFinite(threshold) || threshold < 0 || threshold >= 100) {
    toast("阈值应是 0–100 之间的数字。", { error: true });
    return;
  }
  const button = $("#btn-check");
  button.disabled = true;
  toast("正在核对…", { sticky: true });
  try {
    state.result = await api("/api/check", { method: "POST", json: { threshold } });
    state.exported = null;
    buildCodeIndex();
    applyResult();
    toast("核对完成。");
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
  } finally {
    button.disabled = false;
    updateButtons();
  }
}

/** 把核对结果反映到地图、侧栏汇总和结果表上。 */
function applyResult() {
  if (!state.result) {
    state.statusByCode = new Map();
    map.setStatus(null);
    map.setPoints([]);
    $("#check-stats").hidden = true;
    $("#check-notes").hidden = true;
    $("#check-state").textContent = "";
    $("#export-summary").hidden = true;
    state.exported = null;
    renderLegend();
    renderResults();
    setSteps();
    return;
  }
  const result = state.result;
  const byCode = new Map();
  for (const row of result.area_rows) {
    if (row.code) byCode.set(row.code, row.status);
  }
  state.statusByCode = byCode;
  map.setStatus(byCode);
  map.setPoints(result.point_rows);
  renderCheckSummary();
  renderLegend();
  state.page = 0;
  renderResults();
  setSteps();
}

function renderCheckSummary() {
  const result = state.result;
  const stats = result.stats;
  const area = stats.area_status;
  const point = stats.point_status;
  const stat = (label, value, slug) => `<div class="stat"><span>${label}</span><b class="st-${slug}">${fmtNum(value, 0)}</b></div>`;
  $("#check-stats").innerHTML = [
    `<div class="group-title">面积比对（按行计）</div>`,
    stat("超阈值", area["超阈值"], "over"), stat("仅 Excel 有", area["仅Excel有"], "excel"),
    stat("几何异常", area["几何异常"], "badgeom"),
    stat("无法比较", area["无法比较"], "nocompare"), stat("编码异常", area["编码异常"], "badcode"),
    stat("正常", area["正常"], "ok"), stat("仅矢量有", area["仅矢量有"], "vector"),
    `<div class="group-title">重复（按处计）</div>`,
    stat("台账里重复的编码", stats.n_dup_ledger ?? 0, "badcode"),
    stat("矢量里同一编码多份边界", stats.n_dup_vector ?? stats.n_duplicate ?? 0, "badcode"),
    stat("不同编码但边界重合", stats.n_dup_cross ?? 0, "badcode"),
    `<div class="group-title">经纬度落区（按行计）</div>`,
    stat("落入其他地块", point["落入其他地块"], "over"), stat("区外", point["区外"], "over"),
    stat("坐标异常", point["坐标异常"], "badcode"), stat("无矢量边界", point["无矢量边界"], "nocompare"),
    stat("编码异常", point["编码异常"], "badcode"),
    stat("区内", point["区内"], "ok"), stat("无坐标", point["无坐标"], "vector"),
  ].join("");
  $("#check-stats").hidden = false;
  const notes = $("#check-notes");
  notes.innerHTML = (result.notes || []).map((note) => `<div>${esc(note)}</div>`).join("");
  notes.hidden = !(result.notes && result.notes.length);
  const abnormal = (area["超阈值"] || 0) + (point["区外"] || 0) + (point["落入其他地块"] || 0);
  const broken = area["几何异常"] || 0;
  const dups = (stats.n_dup_ledger || 0) + (stats.n_dup_vector || 0) + (stats.n_dup_cross || 0);
  $("#check-state").textContent = [
    abnormal ? `发现 ${abnormal} 处需要关注` : "",
    broken ? `${broken} 个地块几何异常，未计算面积` : "",
    dups ? `发现 ${dups} 处重复` : "",
  ].filter(Boolean).join("，") || "没有发现超阈值或落区异常";
}

// ---------- ④ 导出 ----------

async function exportFile() {
  const button = $("#btn-export");
  button.disabled = true;
  try {
    const saved = await api("/api/export/save", { method: "POST", json: {} });
    state.exported = saved.path;
    setSteps();
    const box = $("#export-summary");
    box.innerHTML = `已保存到：<div><b>${esc(saved.path)}</b></div><div><button type="button" class="link" id="btn-reveal">打开所在文件夹</button></div>`;
    box.hidden = false;
    box.scrollIntoView({ behavior: "smooth", block: "nearest" });
    $("#btn-reveal").addEventListener("click", () => {
      api("/api/reveal", { method: "POST", json: { path: saved.path } }).catch((err) => toast(err.message, { error: true }));
    });
    toast("已导出 Excel。");
  } catch (err) {
    toast(err.message, { error: true, sticky: true });
  } finally {
    button.disabled = false;
  }
}

// ---------- 结果表 ----------

function bindResults() {
  $("#btn-export").addEventListener("click", exportFile);
  $("#btn-export-download").addEventListener("click", () => {
    const link = document.createElement("a");
    link.href = exportDownloadUrl();
    link.download = "";
    document.body.appendChild(link);
    link.click();
    link.remove();
  });
  $("#tabs").addEventListener("click", (event) => {
    const tab = event.target.closest("button[data-tab]");
    if (!tab) return;
    state.tab = tab.dataset.tab;
    state.page = 0;
    // 换一个页签就把筛选条件换掉：上一个页签的状态在另一个页签里多半不存在，
    // 留着的话表格会空着，而筛选框里看不出原因
    state.chip = defaultChip(state.tab);
    $$("#tabs button").forEach((button) => button.classList.toggle("active", button === tab));
    renderResults();
  });
  $("#table-filter").addEventListener("input", (event) => {
    state.text = event.target.value.trim();
    state.page = 0;
    renderResults();
  });
  $("#chips").addEventListener("click", (event) => {
    const chip = event.target.closest("button[data-chip]");
    if (!chip) return;
    state.chip = chip.dataset.chip;
    state.page = 0;
    renderResults();
  });
  $("#result-table").addEventListener("click", (event) => {
    const header = event.target.closest("th[data-key]");
    if (header) {
      const key = header.dataset.key;
      if (key === "notes") return;
      const dir = state.sort && state.sort.key === key && state.sort.dir === "asc" ? "desc" : "asc";
      state.sort = { key, dir };
      renderResults();
      return;
    }
    const row = event.target.closest("tr[data-key]");
    if (row) selectByKey(row.dataset.key, { moveMap: true });
  });
}

function currentRows() {
  if (state.tab === "area") return state.result.area_rows;
  if (state.tab === "point") return state.result.point_rows;
  return [];
}

function rowKey(row) {
  return `${row.code ?? `raw:${row.raw_code ?? ""}`}|${row.excel_row ?? ""}|${row.lon ?? ""}|${row.lat ?? ""}`;
}

function statusCount(rows, status) {
  let count = 0;
  for (const row of rows) if (row.status === status) count++;
  return count;
}

function renderResults() {
  const hasResult = !!state.result;
  $("#table-tools").hidden = !hasResult || state.tab === "summary";
  $("#chips").hidden = !hasResult || state.tab === "summary";
  $("#pager").hidden = !hasResult || state.tab === "summary";
  const table = $("#result-table");
  const summaryView = $("#summary-view");
  if (!hasResult) {
    table.innerHTML = "";
    if (summaryView) summaryView.remove();
    const empty = $("#table-empty");
    empty.hidden = false;
    empty.textContent = "完成“开始核对”后，结果显示在这里";
    return;
  }
  if (state.tab === "summary") {
    table.innerHTML = "";
    renderSummaryView();
    $("#table-empty").hidden = true;
    return;
  }
  if (summaryView) summaryView.remove();
  const rows = currentRows();
  renderChips(rows);
  renderTable(rows);
}

function renderChips(rows) {
  const chips = state.tab === "area" ? AREA_CHIPS : POINT_CHIPS;
  let total = rows.length;
  // "与 Excel 有关"= 这一行在台账里有记录（几何异常的地块也可能不在台账里）
  if (state.tab === "area") total = rows.filter((row) => row.excel_row != null).length;
  $("#chips").innerHTML = chips.map((chip) => {
    const count = chip.key === "all" ? rows.length
      : chip.key === "excel" ? total
      : chip.key === "dup" ? duplicateCount(rows)
      : statusCount(rows, chip.key);
    return `<button type="button" class="chip ${state.chip === chip.key ? "active" : ""}" data-chip="${esc(chip.key)}" ${count ? "" : "disabled"}>
      ${esc(chip.label || chip.key)}<b>${fmtNum(count, 0)}</b></button>`;
  }).join("");
}

/** 带了重复标记的行：台账里同一个编码有多行、矢量里同一编码有多份边界、或者跟别的编码边界重合。 */
function duplicateCount(rows) {
  return rows.filter((row) => row.duplicate).length;
}

/** 按当前的筛选条件和排序，结果表里应该显示的行。 */
function visibleRows(rows) {
  let visible = rows;
  if (state.tab === "area" && state.chip === "excel") visible = visible.filter((row) => row.excel_row != null);
  else if (state.tab === "area" && state.chip === "dup") visible = visible.filter((row) => row.duplicate);
  else if (state.chip !== "all" && state.chip !== "excel") visible = visible.filter((row) => row.status === state.chip);
  if (state.text) {
    const text = state.text.toLowerCase();
    visible = visible.filter((row) => (
      (row.code || "").toLowerCase().includes(text) || (row.raw_code || "").toLowerCase().includes(text) || (row.name || "").toLowerCase().includes(text)
    ));
  }
  if (state.sort) {
    const { key, dir } = state.sort;
    const sign = dir === "asc" ? 1 : -1;
    // 空值永远排在最后
    visible = [...visible].sort((a, b) => {
      const left = a[key];
      const right = b[key];
      if (left == null && right == null) return 0;
      if (left == null) return 1;
      if (right == null) return -1;
      const compared = typeof left === "number" && typeof right === "number"
        ? left - right
        : String(left).localeCompare(String(right), "zh-CN");
      return compared * sign;
    });
  } else {
    // 需要关注的排前面：超阈值的按差异从大到小，落区有问题的按距离从远到近
    const order = state.tab === "point" ? POINT_ORDER : AREA_ORDER;
    visible = [...visible].sort((a, b) => {
      const rank = (order[a.status] ?? 9) - (order[b.status] ?? 9);
      if (rank) return rank;
      if (state.tab === "area" && a.status === "超阈值") return Math.abs(b.diff_ratio || 0) - Math.abs(a.diff_ratio || 0);
      if (state.tab === "point" && (a.status === "区外" || a.status === "落入其他地块")) return (b.distance_m ?? 0) - (a.distance_m ?? 0);
      return String(a.code ?? "").localeCompare(String(b.code ?? "")) || (a.excel_row ?? 0) - (b.excel_row ?? 0);
    });
  }
  return visible;
}

function renderTable(rows) {
  const columns = state.tab === "point" ? POINT_COLUMNS : AREA_COLUMNS;
  const visible = visibleRows(rows);
  const pages = Math.max(1, Math.ceil(visible.length / PAGE_SIZE));
  if (state.page >= pages) state.page = pages - 1;
  const slice = visible.slice(state.page * PAGE_SIZE, (state.page + 1) * PAGE_SIZE);

  const head = columns.map((column) => {
    const sorted = state.sort && state.sort.key === column.key;
    return `<th data-key="${column.key}" class="${column.num ? "num" : ""}${column.notes ? " no-sort" : ""}">${esc(column.label)}${sorted ? `<span class="arrow">${state.sort.dir === "asc" ? "▲" : "▼"}</span>` : ""}</th>`;
  }).join("");
  const body = slice.map((row) => {
    const key = esc(rowKey(row));
    const selected = state.selectedKey === rowKey(row) ? " selected" : "";
    return `<tr data-key="${key}" class="${selected}">${columns.map((column) => `<td class="${cellClass(row, column)}">${cellHtml(row, column)}</td>`).join("")}</tr>`;
  }).join("");
  $("#result-table").innerHTML = `<thead><tr>${head}</tr></thead><tbody>${body}</tbody>`;
  const empty = $("#table-empty");
  empty.hidden = visible.length > 0;
  empty.textContent = "当前筛选条件下没有记录";
  const pager = $("#pager");
  if (visible.length > PAGE_SIZE) {
    pager.hidden = false;
    pager.innerHTML = `共 ${fmtNum(visible.length, 0)} 条 · 第 ${state.page + 1} / ${pages} 页
      <button type="button" class="ghost" id="page-prev" ${state.page === 0 ? "disabled" : ""}>上一页</button>
      <button type="button" class="ghost" id="page-next" ${state.page + 1 >= pages ? "disabled" : ""}>下一页</button>`;
    $("#page-prev").addEventListener("click", () => { state.page -= 1; renderResults(); });
    $("#page-next").addEventListener("click", () => { state.page += 1; renderResults(); });
  } else {
    pager.hidden = true;
    pager.innerHTML = "";
  }
}

function cellClass(row, column) {
  if (column.status) return "";
  if (column.num) return "num";
  if (column.key === "code") return "code";
  if (column.notes) return "notes";
  if (column.text) return "text";
  return "";
}

function cellHtml(row, column) {
  const value = row[column.key];
  if (column.key === "code") return esc(value ?? row.raw_code ?? "");
  if (column.status) return `<span class="tag st-${STATUS_SLUG[value] || "vector"}">${esc(value)}</span>`;
  if (column.pct) return fmtPct(value);
  if (column.num) return value == null ? "" : fmtNum(value, column.digits != null ? column.digits : 2);
  if (column.notes) return esc((value || []).join("；"));
  if (column.key === "name") return `<div class="clip" title="${esc(value)}">${esc(value)}</div>`;
  return esc(value);
}

function renderSummaryView() {
  const wrap = $("#table-wrap");
  let view = $("#summary-view");
  if (!view) {
    view = document.createElement("div");
    view.id = "summary-view";
    view.className = "summary-view";
    wrap.appendChild(view);
  }
  const result = state.result;
  const stats = result.stats;
  const area = stats.area_status;
  const point = stats.point_status;
  const line = (label, value) => `<div class="stat"><span>${label}</span><b>${esc(value)}</b></div>`;
  const section = (title, items) => `<h3>${esc(title)}</h3><div class="stats">${items.join("")}</div>`;
  view.innerHTML = [
    `<h3>数据</h3><div class="stats">${
      line("Excel 数据行数", stats.n_ledger_rows) + line("矢量地块数（编码合法）", stats.n_parcels)
      + line("两边都有的行数", stats.n_matched) + line("分块地块数", stats.n_multi_part)
      + line("分块有重叠的地块数", stats.n_overlap)
      + line("台账里重复的编码数", stats.n_dup_ledger ?? 0)
      + line("　这些编码占了台账的行数", stats.n_dup_ledger_rows ?? 0)
      + line("矢量里同一编码有多份边界的地块数", stats.n_dup_vector ?? stats.n_duplicate ?? 0)
      + line("不同编码但边界重合的地块对数", stats.n_dup_cross ?? 0)
      + line("带重复标记的比对行数", stats.n_dup_rows ?? 0)
      + line("几何无效的要素数（未计算面积）", stats.n_invalid_features ?? 0)
      + line("没有几何的要素数", stats.n_empty_features ?? 0)
      + line("地块编码前 4 位", stats.prefixes.join("、"))
    }</div>`,
    section("面积比对（按行计）", Object.entries(area).map(([label, value]) => line(label, value))),
    section("经纬度落区（按行计）", Object.entries(point).map(([label, value]) => line(label, value))),
    `<h3>提示</h3>${(result.notes || []).length ? `<ul>${result.notes.map((note) => `<li>${esc(note)}</li>`).join("")}</ul>` : "<p class='hint'>没有需要特别注意的情况。</p>"}`,
  ].join("");
}

/** 让某一行在结果表里选中并可见。当前筛选条件下看不到它时，清掉筛选、翻到它所在的那一页。 */
function showRow(key) {
  state.selectedKey = key;
  if (state.tab === "summary") {
    $$("#tabs button").forEach((button) => button.classList.toggle("active", button.dataset.tab === "area"));
    state.tab = "area";
  }
  let index = visibleRows(currentRows()).findIndex((row) => rowKey(row) === key);
  if (index < 0) {
    state.text = "";
    $("#table-filter").value = "";
    state.chip = "all";
    index = visibleRows(currentRows()).findIndex((row) => rowKey(row) === key);
  }
  if (index >= 0) state.page = Math.floor(index / PAGE_SIZE);
  renderResults();
  const row = $(`#result-table tbody tr[data-key="${CSS.escape(key)}"]`);
  if (row) row.scrollIntoView({ block: "center" });
}

/** 选中一条记录：表格里高亮；moveMap 为真时地图也定位过去（从地图上点进来的不再移动地图）。 */
function selectByKey(key, { moveMap = true } = {}) {
  showRow(key);
  if (!moveMap) return;
  const row = currentRows().find((item) => rowKey(item) === key);
  if (!row) return;
  if (row.code && map.focus(row.code)) return;
  if (row.lon != null && row.lat != null) map.focusPoint(row.lon, row.lat);
}

/** 地图上点了地块或经纬度点。还没核对时只清高亮，不做别的。 */
function onMapSelect(code, { row, cleared } = {}) {
  if (cleared || !code || !state.result) {
    state.selectedKey = null;
    $$("#result-table tbody tr").forEach((tr) => tr.classList.remove("selected"));
    return;
  }
  let target = row ? rowKey(row) : null;
  if (!target) {
    const candidates = currentRows().filter((item) => item.code === code);
    if (!candidates.length) return;
    target = rowKey(candidates[0]);
  }
  selectByKey(target, { moveMap: false });
}

// ---------- 搜索 ----------

function bindSearch() {
  const input = $("#search");
  const results = $("#search-results");
  const render = () => {
    const text = input.value.trim();
    results.innerHTML = "";
    if (!text || !state.codeIndex.length) {
      results.hidden = true;
      return;
    }
    const starts = [];
    const contains = [];
    for (const item of state.codeIndex) {
      if (item.code.startsWith(text)) starts.push(item);
      else if (item.code.includes(text) || item.name.includes(text)) contains.push(item);
    }
    const byParcel = (a, b) => Number(b.hasParcel) - Number(a.hasParcel);      // 有边界的排在前面，能直接定位
    const found = [...starts.sort(byParcel), ...contains.sort(byParcel)];
    const shown = found.slice(0, SEARCH_LIMIT);
    if (!shown.length) {
      results.innerHTML = `<div class="name">没有匹配的地块</div>`;
      results.hidden = false;
      return;
    }
    results.innerHTML = shown.map((item) => (
      `<div data-code="${esc(item.code)}"><span class="code">${esc(item.code)}</span><span class="name">${esc(item.name)}${item.hasParcel ? "" : "（没有矢量边界）"}</span></div>`
    )).join("") + (found.length > shown.length ? `<div class="more">只列出前 ${shown.length} 条（共 ${found.length} 条），多输入几位可以缩小范围</div>` : "");
    results.hidden = false;
  };
  input.addEventListener("input", render);
  input.addEventListener("focus", render);
  input.addEventListener("blur", () => setTimeout(() => { results.hidden = true; }, 150));
  results.addEventListener("mousedown", (event) => {
    const item = event.target.closest("div[data-code]");
    if (!item) return;
    event.preventDefault();
    const code = item.dataset.code;
    results.hidden = true;
    const row = state.result ? currentRows().find((item2) => item2.code === code) : null;
    // 经纬度在落区结果里，不在当前页签的行里：面积比对页签下也要能拿它定位
    const point = state.result ? state.result.point_rows.find((item2) => item2.code === code) : null;
    if (map.focus(code)) {
      if (row) showRow(rowKey(row));                 // 表格联动：清掉挡住它的筛选，翻到它所在的那一页
    } else if (point && point.lon != null && point.lat != null) {
      map.focusPoint(point.lon, point.lat);
      if (row) showRow(rowKey(row));
    } else {
      toast("这个地块在矢量数据里没有边界，也没有可用的经纬度，无法在地图上定位。");
    }
  });
}

// ---------- 设置 ----------

function bindSettings() {
  const dialog = $("#settings-dialog");
  $("#btn-settings").addEventListener("click", () => {
    const s = state.settings;
    $("#set-url").value = s.imagery_url || "";
    $("#set-token").value = s.imagery_token || "";
    $("#set-zoom").value = s.imagery_max_native_zoom;
    $("#set-attribution").value = s.imagery_attribution || "";
    dialog.showModal();
  });
  $("#settings-cancel").addEventListener("click", () => dialog.close());
  $("#settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      state.settings = await api("/api/settings", {
        method: "POST",
        json: {
          imagery_url: $("#set-url").value.trim(),
          imagery_token: $("#set-token").value.trim(),
          imagery_max_native_zoom: Number($("#set-zoom").value),
          imagery_attribution: $("#set-attribution").value,
        },
      });
      map.setImagery(state.settings);
      dialog.close();
      toast("设置已保存。");
    } catch (err) {
      toast(err.message, { error: true, sticky: true });
    }
  });
}

// ---------- 退出 ----------

async function exitApp() {
  const ok = await confirmDialog("退出程序", "确定退出吗？没有导出的核对结果会丢失。", "退出");
  if (!ok) return;
  try {
    await api("/api/shutdown", { method: "POST", json: {} });
  } catch (_) {
    /* 服务端收到请求后立刻开始退出，响应可能收不到 */
  }
  window.removeEventListener("beforeunload", preventClose);
  state.vector = null;
  state.excel = null;
  fatal("程序已退出，可以关闭这个窗口。");
}

function preventClose(event) {
  if (state.vector || state.excel) {
    event.preventDefault();
    event.returnValue = "";
  }
}

// ---------- 样式常量（图例用） ----------
// 配色一律从 map.js 取，不要在这里再抄一份——抄两份就会改漏（颜色对不上、图例缺一项）

const PARCEL_NONE = PARCEL_STYLE.none;

init();
