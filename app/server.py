"""本地 HTTP 服务：给网页界面提供接口。

只监听 127.0.0.1。所有 /api/ 接口都要带启动时生成的随机令牌（请求头 X-App-Token），
并校验 Host，防止用户浏览器里的其他网页跨站调用这个服务。
"""

from __future__ import annotations

import hmac
import logging
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import numpy as np
from flask import Flask, abort, jsonify, request, send_file
from flask.json.provider import DefaultJSONProvider
from werkzeug.exceptions import HTTPException

from app import pipeline
from app.coding import prefix4
from app.crs import manual_presets
from app.excel_io import detect_columns, list_sheets, read_sheet
from app.exporter import export_filename, export_workbook
from app.pipeline import CheckResult, LedgerData, VectorData
from app.settings import save_settings
from app.util import awake_time, jsonable
from app.vector_io import LayerSpec
from app.workspace import EXCEL, VECTOR, MAX_UPLOAD_BYTES, Workspace

log = logging.getLogger(__name__)

APP_NAME = "地块面积核对工具"
APP_VERSION = "0.2.0"
PREVIEW_ROWS = 50


class AppJSONProvider(DefaultJSONProvider):
    """让接口能直接返回 numpy 数值和日期。"""

    ensure_ascii = False

    @staticmethod
    def default(o):  # noqa: ANN001 —— Flask 约定的签名
        if isinstance(o, np.generic):
            return o.item()
        if hasattr(o, "isoformat"):
            return o.isoformat()
        return str(o)


class Session:
    """一次核对会话里的全部状态。单用户，所有修改都加锁。"""

    def __init__(self, workspace: Workspace, settings: dict, data_dir: Path):
        self.lock = threading.RLock()
        self.workspace = workspace
        self.settings = dict(settings)
        self.data_dir = data_dir
        self.specs: list[LayerSpec] = []
        self.vector: VectorData | None = None
        self.excel_path: Path | None = None
        self.excel_name: str = ""
        self.ledger: LedgerData | None = None
        self.result: CheckResult | None = None
        self.page_id: str = ""      # 当前页面的标识，用来分辨"刷新"和"新开窗口"

    def reset(self) -> None:
        with self.lock:
            self.specs = []
            self.vector = None
            self.excel_path = None
            self.excel_name = ""
            self.ledger = None
            self.result = None
            self.workspace.clear()

    def workbook_bytes(self) -> bytes:
        """按当前核对结果生成 Excel 文件内容（调用方负责加锁）。"""
        if self.result is None or self.vector is None or self.ledger is None:
            raise ValueError("还没有核对结果，请先点“开始核对”")
        return export_workbook(
            pipeline.export_meta(self.vector, self.ledger, self.result.threshold),
            self.result.stats, self.result.threshold,
            self.result.area_rows, self.result.point_rows, self.result.part_rows,
            self.result.problem_rows, self.result.dup_rows,
        )


class RuntimeHooks:
    """退出控制：点“退出程序”立即退出；页面没了就自动退出，不在后台留进程。

    页面关闭时会通知服务端，之后 60 秒内没有再访问接口就退出。但浏览器不一定能把这个通知发出来
    （崩溃、被强行结束），所以页面开着时每 30 秒发一次心跳：连续 10 分钟没有任何请求，就开始怀疑
    页面已经关了；再过 3 分钟还没有请求才退出，页面还开着的话，这期间的心跳会打消怀疑。
    计时用电脑“醒着”的时间，合盖睡一晚不算空闲。
    """

    PAGE_CLOSED_WAIT = 60.0     # 收到“页面已关闭”的通知后等这么久
    IDLE_WAIT = 600.0           # 没有通知时，接口这么久没有任何请求就开始怀疑
    IDLE_GRACE = 180.0          # 开始怀疑后再等这么久
    TICK = 0.5                  # 多久看一次计时

    def __init__(self, clock: Callable[[], float] = awake_time):
        self.shutdown_event = threading.Event()
        self._clock = clock
        self._lock = threading.Lock()
        self._last_activity = clock()
        self._closed_at: float | None = None
        self._idle_since: float | None = None

    def start(self) -> None:
        threading.Thread(target=self._watch, name="exit-watch", daemon=True).start()

    def on_activity(self) -> None:
        with self._lock:
            self._last_activity = self._clock()
            self._closed_at = None
            self._idle_since = None

    def on_page_closed(self) -> None:
        with self._lock:
            if self._closed_at is None:
                self._closed_at = self._clock()

    def shutdown(self) -> None:
        self.shutdown_event.set()

    def tick(self) -> None:
        """看一眼计时，该退出就退出。"""
        with self._lock:
            now = self._clock()
            if self._closed_at is not None:
                expired = now - self._closed_at >= self.PAGE_CLOSED_WAIT
            elif now - self._last_activity < self.IDLE_WAIT:
                self._idle_since = None
                return
            elif self._idle_since is None:
                self._idle_since = now
                return
            else:
                expired = now - self._idle_since >= self.IDLE_GRACE
        if expired:
            self.shutdown()

    def _watch(self) -> None:
        while not self.shutdown_event.wait(self.TICK):
            self.tick()


# ---------- 给界面的摘要 ----------

def vector_summary(vector: VectorData) -> dict:
    parcels = vector.parcels
    return {
        "loaded": True,
        "layers": vector.layers,
        "stats": vector.stats,
        "n_parcels": len(parcels),
        "n_bad": len(vector.bad_parcels),
        "n_multi_part": sum(1 for parcel in parcels.values() if parcel.part_count > 1),
        "n_duplicate": sum(1 for parcel in parcels.values() if parcel.duplicates),
        "n_dup_conflict": sum(1 for parcel in parcels.values() if any(d.kind == "conflict" for d in parcel.duplicates)),
        # 同一编码有多份边界记录（真的重复记录），跟"一个要素里两块重叠"分开算
        "n_dup_vector": sum(1 for parcel in parcels.values() if any(not d.same_feature for d in parcel.duplicates)),
        "n_dup_self": sum(1 for parcel in parcels.values() if any(d.same_feature for d in parcel.duplicates)),
        "n_dup_cross": sum(len(parcel.cross_duplicates) for parcel in parcels.values()) // 2,
        "prefixes": sorted({prefix4(code) for code in parcels}),
    }


def ledger_summary(ledger: LedgerData) -> dict:
    rows = ledger.rows
    code_counts = Counter(row.code for row in rows if row.code)
    note_counts = Counter(note for row in rows for note in row.notes if "重复" not in note)
    return {
        "loaded": True,
        "filename": ledger.filename,
        "sheet": ledger.sheet,
        "mapping": ledger.mapping,
        "columns": ledger.columns,
        "n_rows": len(rows),
        "n_valid_codes": sum(code_counts.values()),
        "n_dup_codes": sum(1 for count in code_counts.values() if count > 1),
        "n_with_coords": sum(1 for row in rows if row.has_coords),
        "n_with_area": sum(1 for row in rows if row.area is not None and row.area > 0),
        "prefixes": sorted({prefix4(code) for code in code_counts}),
        "notes": [f"{note}（{count} 行）" for note, count in note_counts.most_common(8)],
    }


def result_payload(result: CheckResult) -> dict:
    return {
        "threshold": result.threshold,
        "area_rows": result.area_rows,
        "point_rows": result.point_rows,
        "n_parts": len(result.part_rows),
        "n_problems": len(result.problem_rows),
        "n_duplicates": len(result.dup_rows),
        "dup_rows": result.dup_rows,
        "stats": result.stats,
        "notes": result.notes,
    }


def state_payload(session: Session) -> dict:
    return {
        "app": {"name": APP_NAME, "version": APP_VERSION},
        "settings": session.settings,
        "manual_crs_presets": manual_presets(),
        "vector": vector_summary(session.vector) if session.vector else {"loaded": False},
        "excel": ledger_summary(session.ledger) if session.ledger else {"loaded": False},
        "result": result_payload(session.result) if session.result else None,
    }


# ---------- 应用 ----------

def create_app(session: Session, token: str, web_dir: Path, hooks: RuntimeHooks) -> Flask:
    app = Flask(APP_NAME, static_folder=str(web_dir / "static"), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    app.json = AppJSONProvider(app)

    @app.before_request
    def guard() -> None:
        if request.path.startswith("/api/"):
            if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
                abort(403, description="这个页面不是从本机打开的，不能访问。")
            supplied = request.headers.get("X-App-Token") or request.args.get("t") or ""
            if not hmac.compare_digest(supplied, token):
                abort(401, description="这个页面不是程序这次启动时打开的（访问令牌不对）。\n"
                                       "请关闭这个窗口，重新双击“地块面积核对工具.exe”。")
            hooks.on_activity()

    @app.errorhandler(ValueError)
    def value_error(exc: ValueError):
        return jsonify({"error": str(exc)}), 400

    @app.errorhandler(HTTPException)
    def http_error(exc: HTTPException):
        if exc.code == 413:
            return jsonify({"error": "上传的数据量过大"}), 413
        return jsonify({"error": exc.description}), exc.code

    @app.errorhandler(Exception)
    def unexpected(exc: Exception):
        log.exception("接口出错")
        return jsonify({"error": f"程序内部错误：{exc}"}), 500

    def static_stamp() -> str:
        """脚本和样式文件的版本标记：取它们最近一次的修改时间。

        页面地址每次启动都不一样，但脚本的地址是固定的。带上版本标记后，
        程序升级了浏览器就不会接着用旧缓存的脚本。
        """
        latest = max((path.stat().st_mtime for path in (web_dir / "static").rglob("*") if path.is_file()), default=0)
        return str(int(latest))

    @app.get("/")
    def index():
        html = (web_dir / "index.html").read_text("utf-8")
        return app.response_class(html.replace("__STAMP__", static_stamp()), mimetype="text/html",
                                  headers={"Cache-Control": "no-store"})

    @app.get("/api/ping")
    def ping():
        return jsonify({"ok": True, "name": APP_NAME, "version": APP_VERSION})

    @app.get("/api/state")
    def get_state():
        with session.lock:
            return jsonify(state_payload(session))

    @app.post("/api/reset")
    def reset():
        """清空会话。

        带 page_id 且跟当前页面相同，说明是刷新页面：数据留着不清，
        否则按一下 F5 前面导入的矢量、Excel 和核对结果全没了。
        不带 page_id（界面上"清空全部数据"按钮）就一定清。
        """
        data = request.get_json(silent=True) or {}
        page = str(data.get("page_id") or "")
        with session.lock:
            if page and page == session.page_id:
                return jsonify(state_payload(session))
            session.page_id = page
            session.reset()
        return jsonify(state_payload(session))

    # ---- 矢量 ----

    @app.post("/api/vector/upload")
    def vector_upload():
        entered = time.perf_counter()
        files = request.files.getlist("files")
        received = time.perf_counter()
        if not files:
            raise ValueError("没有收到文件")
        rels = request.form.getlist("paths")
        pairs = [(rels[i] if i < len(rels) else f.filename, f.stream) for i, f in enumerate(files)]
        with session.lock:
            saved = session.workspace.save_uploads(VECTOR, pairs)
            landed = time.perf_counter()
            warnings: list[str] = []
            try:
                session.workspace.extract_zips(VECTOR)
            except ValueError as exc:
                warnings.append(str(exc))
            unpacked = time.perf_counter()
            session.specs = pipeline.inventory(session.workspace.dir_for(VECTOR))
            log.info("上传 %d 个文件：接收 %.1f 秒，落盘 %.1f 秒，解压 %.1f 秒，扫描 %d 个图层 %.1f 秒",
                     len(saved), received - entered, landed - received, unpacked - landed,
                     len(session.specs), time.perf_counter() - unpacked)
            session.vector = None
            session.result = None
            return jsonify({
                "saved": saved,
                "specs": [pipeline.layer_summary(spec) for spec in session.specs],
                "warnings": warnings,
            })

    @app.post("/api/vector/load")
    def vector_load():
        data = request.get_json(silent=True) or {}
        with session.lock:
            session.vector = pipeline.load_vectors(session.specs, data.get("layers") or [])
            session.result = None
            return jsonify(vector_summary(session.vector))

    @app.get("/api/vector/geojson")
    def vector_geojson():
        with session.lock:
            if session.vector is None:
                raise ValueError("还没有载入矢量数据")
            text = session.vector.geojson()
        return app.response_class(text, mimetype="application/json")

    # ---- Excel ----

    @app.post("/api/excel/upload")
    def excel_upload():
        uploads = request.files.getlist("file") or request.files.getlist("files")
        upload = uploads[0] if uploads else None
        if upload is None or not upload.filename:
            raise ValueError("没有收到文件")
        if Path(upload.filename).suffix.lower() not in (".xlsx", ".xls", ".csv"):
            raise ValueError("请选择 xlsx、xls 或 csv 文件")
        with session.lock:
            session.workspace.clear(EXCEL)
            saved = session.workspace.save_uploads(EXCEL, [(upload.filename, upload.stream)])
            session.excel_path = session.workspace.dir_for(EXCEL).joinpath(*saved[0].split("/"))
            session.excel_name = Path(saved[0]).name
            session.ledger = None
            session.result = None
            sheets = list_sheets(session.excel_path)
        return jsonify({
            "filename": session.excel_name,
            "sheets": [{"name": s.name, "rows": s.rows, "columns": s.columns, "empty": s.rows == 0} for s in sheets],
        })

    @app.post("/api/excel/inspect")
    def excel_inspect():
        data = request.get_json(silent=True) or {}
        sheet = data.get("sheet") or None
        with session.lock:
            if session.excel_path is None:
                raise ValueError("还没有上传 Excel 文件")
            df = read_sheet(session.excel_path, sheet)
        guess = detect_columns(df)
        preview = [{str(col): jsonable(val) for col, val in row.items()} for row in df.head(PREVIEW_ROWS).to_dict("records")]
        return jsonify({
            "sheet": sheet or "", "n_rows": len(df), "columns": [str(col) for col in df.columns],
            "guess": pipeline.guess_summary(guess), "preview": preview,
        })

    @app.post("/api/excel/load")
    def excel_load():
        data = request.get_json(silent=True) or {}
        sheet = data.get("sheet") or None
        mapping = data.get("mapping") or None
        with session.lock:
            if session.excel_path is None:
                raise ValueError("还没有上传 Excel 文件")
            session.ledger = pipeline.load_ledger_data(session.excel_path, session.excel_name, sheet, mapping)
            session.result = None
            return jsonify(ledger_summary(session.ledger))

    # ---- 核对与导出 ----

    @app.post("/api/check")
    def check():
        data = request.get_json(silent=True) or {}
        threshold = None
        if data.get("threshold") is not None:
            try:
                threshold = float(data["threshold"]) / 100      # 界面传的是百分数，例如 10 表示 10%
            except (TypeError, ValueError):
                raise ValueError("阈值需要是数字（百分数，例如 10）") from None
        with session.lock:
            if session.vector is None:
                raise ValueError("请先导入矢量数据")
            if session.ledger is None:
                raise ValueError("请先导入 Excel")
            threshold = session.settings["threshold"] if threshold is None else threshold
            if not 0 <= threshold < 1:
                raise ValueError("阈值需要在 0% 到 100% 之间")
            session.settings["threshold"] = threshold
            session.result = pipeline.run_check(session.vector, session.ledger, threshold)
            return jsonify(result_payload(session.result))

    @app.get("/api/export")
    def export():
        """让浏览器下载结果文件。"""
        with session.lock:
            data = session.workbook_bytes()
        return send_file(
            BytesIO(data), as_attachment=True, download_name=export_filename(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.post("/api/export/save")
    def export_save():
        """直接把结果存到"下载"文件夹，返回保存路径。"""
        with session.lock:
            data = session.workbook_bytes()
        stem = export_filename()[:-len(".xlsx")]
        folder = downloads_dir()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder.joinpath(f"{stem}.xlsx")
        index = 1
        while target.exists():
            target = folder.joinpath(f"{stem}({index}).xlsx")
            index += 1
        target.write_bytes(data)
        return jsonify({"path": str(target), "folder": str(folder), "name": target.name})

    @app.post("/api/reveal")
    def reveal():
        data = request.get_json(silent=True) or {}
        path = Path(str(data.get("path") or ""))
        if not path.is_file():
            raise ValueError("文件不存在")
        subprocess.Popen(["explorer", f'/select,"{path}"'])
        return jsonify({"ok": True})

    # ---- 设置与退出 ----

    @app.get("/api/settings")
    def get_settings():
        with session.lock:
            return jsonify(session.settings)

    @app.post("/api/settings")
    def post_settings():
        changes = request.get_json(silent=True) or {}
        with session.lock:
            session.settings = save_settings(session.data_dir, {**session.settings, **changes})
            return jsonify(session.settings)

    @app.post("/api/page-closed")
    def page_closed():
        hooks.on_page_closed()
        return jsonify({"ok": True})

    @app.post("/api/shutdown")
    def shutdown():
        hooks.shutdown()
        return jsonify({"ok": True})

    return app


def downloads_dir() -> Path:
    folder = Path.home() / "Downloads"
    return folder if folder.is_dir() else Path.home()
