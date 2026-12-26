// 地图：Esri 影像底图 + 地块边界 + 经纬度点
//
// 地块用 Canvas 渲染，两万个面也能拖动流畅。选中高亮单独放在更上层的面板里，用 SVG 画，不会被 Canvas 盖住。

export const PARCEL_STYLE = {
  none: { color: "#1565c0", weight: 1.5, fillColor: "#42a5f5", fillOpacity: 0.22 },      // 还没核对
  "正常": { color: "#1b5e20", weight: 1.5, fillColor: "#43a047", fillOpacity: 0.25 },
  "超阈值": { color: "#b71c1c", weight: 2.5, fillColor: "#e53935", fillOpacity: 0.42 },
  "仅矢量有": { color: "#78909c", weight: 1, fillColor: "#90a4ae", fillOpacity: 0.08 },
  "无法比较": { color: "#e65100", weight: 2, fillColor: "#fb8c00", fillOpacity: 0.35 },
  "编码异常": { color: "#4a148c", weight: 1.5, fillColor: "#8e24aa", fillOpacity: 0.3 },
  "几何异常": { color: "#c2185b", weight: 2.5, fillColor: "#e91e63", fillOpacity: 0.4 },   // 几何有问题，没算面积
};

export const POINT_COLOR = {
  "区内": "#1b5e20",
  "区外": "#b71c1c",
  "落入其他地块": "#b71c1c",
  "无矢量边界": "#e65100",
  "坐标异常": "#4a148c",
};

const HIGHLIGHT_STYLE = { color: "#ffd600", weight: 4, fill: false, opacity: 1 };
const LINK_STYLE = { color: "#b71c1c", weight: 1.5, dashArray: "6 6", opacity: 0.9 };
const DOT_PIXELS = 14;            // 地块在屏幕上不到这个像素数时，在它的中心画个圆点，放大后圆点自动消失

function eachCoordinate(geometry, visit) {
  const walk = (coords) => {
    if (typeof coords[0] === "number") visit(coords[0], coords[1]);
    else for (const child of coords) walk(child);
  };
  walk(geometry.coordinates);
}

export class ParcelMap {
  /**
   * @param {HTMLElement} element 地图容器
   * @param {object} settings 影像设置（imagery_url、imagery_token、imagery_attribution、imagery_max_native_zoom）
   * @param {object} handlers { onSelect(code, { row }), onImageryError() }
   */
  constructor(element, settings, handlers = {}) {
    this.onSelect = handlers.onSelect || null;
    this.onImageryError = handlers.onImageryError || null;
    this.map = L.map(element, { preferCanvas: true, zoomControl: false, attributionControl: true });
    L.control.zoom({ position: "bottomright" }).addTo(this.map);
    this.map.setView([34.0, 108.0], 5);
    this.map.attributionControl.setPrefix("");

    // 高亮层：比地块层高，并且不响应鼠标，免得挡住地块的点击
    const pane = this.map.createPane("highlight");
    pane.style.zIndex = 450;
    pane.style.pointerEvents = "none";

    this.renderer = L.canvas({ padding: 0.5 });
    this.parcels = null;
    this.features = new Map();     // 要素 id → feature
    this.byCode = new Map();       // 地块编码 → feature
    this.status = new Map();       // 要素 id → 状态文字
    this.points = L.layerGroup().addTo(this.map);
    this.links = L.layerGroup().addTo(this.map);
    this.dots = L.featureGroup().addTo(this.map);
    this.dotsById = new Map();    // 要素 id → 圆点
    this.dotShown = new Map();    // 要素 id → 圆点此刻是否显示
    this.bounds = new Map();      // 要素 id → 经纬度范围
    this.highlightLayer = null;
    this.selectedId = null;
    this.imagery = null;
    this.setImagery(settings);

    // 点到空白处取消选中；缩放变化后重新判断哪些地块小到需要画圆点
    this.map.on("click", () => this.clearSelection());
    this.map.on("zoomend", () => this.updateDots());
  }

  setImagery(settings) {
    if (this.imagery) {
      this.map.removeLayer(this.imagery);
      this.imagery = null;
    }
    let url = (settings.imagery_url || "").trim();
    const key = (settings.imagery_token || "").trim();
    if (!url) return;
    if (key) {
      url = url.includes("{ACCESS_TOKEN}")
        ? url.split("{ACCESS_TOKEN}").join(encodeURIComponent(key))
        : url + (url.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(key);
    }
    this.imagery = L.tileLayer(url, {
      maxZoom: 23,
      maxNativeZoom: Number(settings.imagery_max_native_zoom) || 19,
      attribution: settings.imagery_attribution || "",
      keepBuffer: 2,
    });
    let reported = false;
    this.imagery.on("tileerror", () => {
      if (reported) return;
      reported = true;
      if (this.onImageryError) this.onImageryError();
    });
    this.imagery.addTo(this.map);
  }

  setParcels(geojson) {
    if (this.parcels) this.map.removeLayer(this.parcels);
    this.features.clear();
    this.byCode.clear();
    this.status.clear();
    this.selectedId = null;
    this.clearHighlight();
    this.dots.clearLayers();
    this.dotsById.clear();
    this.dotShown.clear();
    this.bounds.clear();
    this.parcels = L.geoJSON(geojson, {
      renderer: this.renderer,
      smoothFactor: 0.8,
      style: (feature) => this.styleFor(feature),
      onEachFeature: (feature, layer) => {
        this.features.set(feature.id, feature);
        this.bounds.set(feature.id, layer.getBounds());
        if (feature.properties.c) this.byCode.set(feature.properties.c, feature);
        layer.bindTooltip(() => this.tooltipFor(feature), { sticky: true, direction: "top", className: "parcel-tip" });
        layer.on("click", (event) => {
          L.DomEvent.stopPropagation(event);
          this.select(feature.id, { notify: true });
        });
      },
    }).addTo(this.map);
    this.updateDots();
  }

  /** 地块分散得比较开时，缩放到看得全的范围，单个地块还不到一个像素，像是没载入。
   *  这时在每个地块中心画一个圆点；放大到地块本身看得清了，圆点自动去掉。 */
  updateDots() {
    if (!this.bounds.size) return;
    const pixelsPerDegree = (256 * 2 ** this.map.getZoom()) / 360;
    for (const [id, bounds] of this.bounds) {
      const size = Math.max(bounds.getEast() - bounds.getWest(), bounds.getNorth() - bounds.getSouth()) * pixelsPerDegree;
      const wanted = size < DOT_PIXELS;
      if (wanted === this.dotShown.get(id)) continue;
      this.dotShown.set(id, wanted);
      let dot = this.dotsById.get(id);
      if (!dot) {
        dot = L.circleMarker(bounds.getCenter(), { radius: 5, weight: 1.5, color: "#ffffff", renderer: this.renderer });
        dot.on("click", (event) => {
          L.DomEvent.stopPropagation(event);
          this.select(id, { notify: true });
        });
        this.dotsById.set(id, dot);
      }
      dot.setStyle({ fillColor: this.styleFor(this.features.get(id)).color });
      if (wanted) this.dots.addLayer(dot);
      else this.dots.removeLayer(dot);
    }
  }

  /** 按核对结果给地块着色。statusByCode：地块编码 → 状态文字；传 null 表示还没核对。 */
  setStatus(statusByCode) {
    this.status.clear();
    if (statusByCode) {
      for (const [id, feature] of this.features) {
        const code = feature.properties.c;
        this.status.set(id, code ? (statusByCode.get(code) || "仅矢量有") : "编码异常");
      }
    }
    if (this.parcels) this.parcels.eachLayer((layer) => layer.setStyle(this.styleFor(layer.feature)));
    for (const [id, dot] of this.dotsById) {
      if (this.dotShown.get(id)) dot.setStyle({ fillColor: this.styleFor(this.features.get(id)).color });
    }
  }

  styleFor(feature) {
    const status = this.status.get(feature.id) || (feature.properties.c ? "none" : "编码异常");
    return PARCEL_STYLE[status] || PARCEL_STYLE.none;
  }

  tooltipFor(feature) {
    const p = feature.properties;
    const status = this.status.get(feature.id) || "";
    const name = p.n ? ` · ${escapeHtml(p.n)}` : "";
    const area = p.a == null ? "" : ` · ${Number(p.a).toLocaleString("zh-CN", { maximumFractionDigits: 2 })} ㎡`;
    const parts = p.p > 1 ? ` · ${p.p} 块` : "";
    const why = p.why ? ` · <b>几何无效：${escapeHtml(p.why)}（未计算面积）</b>` : "";
    const tag = status ? ` <b>[${escapeHtml(status)}]</b>` : "";
    return `<span class="code">${escapeHtml(p.c || p.r || "（无编码）")}</span>${name}${area}${parts}${why}${tag}`;
  }

  /** 画经纬度点。rows 是核对结果里的 point_rows。 */
  setPoints(rows) {
    this.points.clearLayers();
    this.links.clearLayers();
    for (const row of rows) {
      if (row.lon == null || row.lat == null) continue;
      const color = POINT_COLOR[row.status] || "#546e7a";
      const marker = L.circleMarker([row.lat, row.lon], {
        radius: 6, color: "#ffffff", weight: 1.5, fillColor: color, fillOpacity: 0.95,
      });
      const distance = row.distance_m == null ? "" : `，到本地块边界约 ${row.distance_m} 米`;
      marker.bindTooltip(
        `<span class="code">${escapeHtml(row.code || row.raw_code || "（无编码）")}</span> <b>${escapeHtml(row.status)}</b>${distance}`,
        { direction: "top", className: "parcel-tip" },
      );
      marker.on("click", (event) => {
        L.DomEvent.stopPropagation(event);
        if (this.onSelect) this.onSelect(row.code, { row, fromMap: true });
      });
      marker.addTo(this.points);
      if ((row.status === "区外" || row.status === "落入其他地块") && row.code) {
        const target = this.nearestVertex(row, row.code);
        if (target) L.polyline([[row.lat, row.lon], target], LINK_STYLE).addTo(this.links);
      }
    }
  }

  /** 地块边界上离这个点最近的顶点（经纬度）。 */
  nearestVertex(row, code) {
    const feature = this.byCode.get(code);
    if (!feature) return null;
    const cos = Math.cos((row.lat * Math.PI) / 180);
    let best = null;
    let bestDistance = Infinity;
    eachCoordinate(feature.geometry, (lng, lat) => {
      const dx = (lng - row.lon) * cos;
      const dy = lat - row.lat;
      const distance = dx * dx + dy * dy;
      if (distance < bestDistance) {
        bestDistance = distance;
        best = [lat, lng];
      }
    });
    return best;
  }

  /** 选中并缩放到某个地块。返回是否找到。 */
  focus(code, { zoom = 17 } = {}) {
    const feature = this.byCode.get(code);
    if (!feature) return false;
    this.select(feature.id);
    const bounds = L.geoJSON(feature.geometry).getBounds();
    this.map.fitBounds(bounds.pad(0.6), { maxZoom: zoom });
    return true;
  }

  focusPoint(lon, lat) {
    this.map.setView([lat, lon], Math.max(this.map.getZoom(), 16));
  }

  fitAll() {
    if (!this.parcels) return;
    const bounds = this.parcels.getBounds();
    if (bounds.isValid()) this.map.fitBounds(bounds.pad(0.05));
  }

  select(id, { notify = false } = {}) {
    this.selectedId = id;
    this.clearHighlight();
    const feature = this.features.get(id);
    if (feature) {
      this.highlightLayer = L.geoJSON(feature.geometry, {
        pane: "highlight", style: HIGHLIGHT_STYLE, interactive: false, smoothFactor: 0,
      }).addTo(this.map);
    }
    if (notify && this.onSelect) {
      this.onSelect(feature.properties.c, { feature, fromMap: true });
    }
  }

  clearSelection() {
    this.selectedId = null;
    this.clearHighlight();
    if (this.onSelect) this.onSelect(null, { fromMap: true, cleared: true });
  }

  clearHighlight() {
    if (this.highlightLayer) {
      this.map.removeLayer(this.highlightLayer);
      this.highlightLayer = null;
    }
  }
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}
