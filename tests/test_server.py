"""app.server（接口）和 app.settings 的单元测试。"""

import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import openpyxl
import pytest
from pyproj import Transformer
from shapely.geometry import box

from app import server
from app.server import RuntimeHooks, Session, create_app
from app.settings import DEFAULT_SETTINGS, load_settings, save_settings, validate_settings
from app.util import awake_time
from app.workspace import Workspace

TOKEN = "test-token"
A, B = "1410213920007", "1410213920009"
X0, Y0 = 500_000, 3_500_000


def auth(**extra):
    return {"X-App-Token": TOKEN, **extra}


class FakeClock:
    """测试用的时钟：只在调用 advance 时才往前走。"""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def env(tmp_path, monkeypatch):
    web = tmp_path / "web"
    (web / "static").mkdir(parents=True)
    (web / "index.html").write_text("<html>界面</html>", encoding="utf-8")
    data_dir = tmp_path / "data"
    session = Session(Workspace(tmp_path / "work"), dict(DEFAULT_SETTINGS), data_dir)
    clock = FakeClock()
    hooks = RuntimeHooks(clock=clock)
    app = create_app(session, TOKEN, web, hooks)
    app.config["TESTING"] = True
    monkeypatch.setattr(server, "downloads_dir", lambda: tmp_path / "Downloads")
    return SimpleNamespace(client=app.test_client(), session=session, hooks=hooks, clock=clock,
                           tmp=tmp_path, data_dir=data_dir)


def shp_files(tmp_path, codes=(A, B), name="dk"):
    path = tmp_path / f"{name}.shp"
    path.parent.mkdir(parents=True, exist_ok=True)
    gpd.GeoDataFrame(
        {"DKMC": [f"地块{i}" for i in range(len(codes))], "DKDM": list(codes)},
        geometry=[box(X0 + 1000 * i, Y0, X0 + 1000 * i + 500, Y0 + 400) for i in range(len(codes))],
        crs="EPSG:4546",
    ).to_file(path)
    return [(p.name, p.read_bytes()) for p in sorted(tmp_path.glob(f"{name}.*"))]


def upload(client, url, files):
    data = {"paths": [name for name, _ in files]}
    for stream, filename in [(io.BytesIO(content), name) for name, content in files]:
        data.setdefault("files", []).append((stream, filename))
    return client.post(url, data=data, headers=auth())


def excel_bytes():
    book = openpyxl.Workbook()
    book.active.append(["地块名称", "地块编码", "经度", "纬度", "占地面积"])
    trans = Transformer.from_crs("EPSG:4546", "EPSG:4490", always_xy=True)
    for code, area, (x, y) in ((A, 200000.0, (X0 + 250, Y0 + 200)), (B, 100000.0, (X0 + 1200, Y0 + 200))):
        lon, lat = trans.transform(x, y)
        book.active.append(["地块", code, lon, lat, area])
    book.create_sheet("空表")
    sink = io.BytesIO()
    book.save(sink)
    return sink.getvalue()


# ---------- 访问控制 ----------

def test_api_requires_token(env):
    response = env.client.get("/api/state")
    assert response.status_code == 401 and "重新双击" in response.json["error"]      # 提示要说清楚怎么办
    assert env.client.get("/api/state", headers={"X-App-Token": "wrong"}).status_code == 401
    assert env.client.get("/api/state", headers=auth()).status_code == 200
    assert env.client.get(f"/api/state?t={TOKEN}").status_code == 200


def test_api_rejects_foreign_host(env):
    response = env.client.get("/api/state", headers=auth(Host="evil.example"))
    assert response.status_code == 403


def test_index_is_served_without_token(env):
    response = env.client.get("/")
    assert response.status_code == 200 and "界面" in response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"


def test_static_files_carry_a_version_stamp(env):
    # 脚本和样式的地址带上版本标记：程序升级后浏览器不会接着用旧缓存的脚本
    web = env.tmp / "web"
    script = web / "static" / "js" / "app.js"
    script.parent.mkdir()
    script.write_text("console.log(1)", encoding="utf-8")
    (web / "index.html").write_text('<script src="/static/js/app.js?v=__STAMP__"></script>', encoding="utf-8")
    html = env.client.get("/").get_data(as_text=True)
    assert f'app.js?v={int(script.stat().st_mtime)}"' in html and "__STAMP__" not in html


# ---------- 状态 ----------

def test_initial_state(env):
    state = env.client.get("/api/state", headers=auth()).json
    assert state["vector"] == {"loaded": False} and state["excel"] == {"loaded": False}
    assert state["result"] is None
    assert state["settings"]["threshold"] == 0.10
    assert "World_Imagery" in state["settings"]["imagery_url"]
    assert state["manual_crs_presets"][0]["type"] == "cgcs2000_geo"


# ---------- 矢量 ----------

def load_vector(env):
    client = env.client
    files = shp_files(env.tmp)
    response = upload(client, "/api/vector/upload", files)
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.json
    assert body["saved"] == [name for name, _ in files] and body["warnings"] == []
    assert len(body["specs"]) == 1
    spec = body["specs"][0]
    assert spec["code_field"] == "DKDM" and spec["is_polygon"] and spec["crs"]["kind"] == "cgcs2000_proj"
    return spec


def test_vector_upload_and_load(env):
    spec = load_vector(env)
    response = env.client.post("/api/vector/load", json={"layers": [{"id": spec["id"]}]}, headers=auth())
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.json["n_parcels"] == 2 and response.json["stats"]["bad_codes"] == 0
    assert response.json["prefixes"] == ["1410"]

    geo = env.client.get("/api/vector/geojson", headers=auth())
    assert geo.status_code == 200
    features = geo.json["features"]
    assert sorted(f["properties"]["c"] for f in features) == [A, B]


def test_vector_upload_accepts_zip(env):
    sidecars = shp_files(env.tmp / "src", codes=(A,), name=f"初步调查_{A}")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:          # Python 写中文文件名会打 UTF-8 标记
        for name, content in sidecars:
            archive.writestr(f"初步调查_{A}/{name}", content)
    response = upload(env.client, "/api/vector/upload", [(f"初步调查_{A}.zip", buffer.getvalue())])
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.json["specs"][0]["file_code"] == A
    assert not (env.session.workspace.dir_for("vector") / f"初步调查_{A}.zip").exists()


def test_vector_upload_reports_bad_zip_but_continues(env):
    good = shp_files(env.tmp)
    response = upload(env.client, "/api/vector/upload", good + [("坏.zip", b"not a zip")])
    assert response.status_code == 200
    assert len(response.json["specs"]) == 1
    assert any("坏.zip" in warning for warning in response.json["warnings"])


def test_vector_upload_without_files(env):
    response = env.client.post("/api/vector/upload", data={}, headers=auth())
    assert response.status_code == 400 and "没有收到文件" in response.json["error"]


def test_vector_load_errors_are_user_friendly(env):
    load_vector(env)
    response = env.client.post("/api/vector/load", json={"layers": [{"id": "nope", "name": "甲图层"}]}, headers=auth())
    assert response.status_code == 400 and "甲图层" in response.json["error"]
    response = env.client.post("/api/vector/load", json={"layers": []}, headers=auth())
    assert response.status_code == 400 and "至少选择" in response.json["error"]


def test_geojson_before_load(env):
    response = env.client.get("/api/vector/geojson", headers=auth())
    assert response.status_code == 400 and "还没有载入" in response.json["error"]


def test_reupload_clears_loaded_vector(env):
    spec = load_vector(env)
    env.client.post("/api/vector/load", json={"layers": [{"id": spec["id"]}]}, headers=auth())
    assert env.client.get("/api/state", headers=auth()).json["vector"]["loaded"]
    load_vector(env)
    assert env.client.get("/api/state", headers=auth()).json["vector"] == {"loaded": False}


# ---------- Excel、核对、导出 ----------

def load_excel(env):
    response = upload(env.client, "/api/excel/upload", [("地块信息.xlsx", excel_bytes())])
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def load_ledger(env):
    load_excel(env)
    response = env.client.post("/api/excel/load", json={"sheet": "Sheet"}, headers=auth())
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def test_excel_upload_lists_sheets(env):
    body = load_excel(env)
    assert body["filename"] == "地块信息.xlsx"
    assert [(s["name"], s["rows"], s["empty"]) for s in body["sheets"]] == [("Sheet", 2, False), ("空表", 0, True)]


def test_excel_upload_rejects_other_types(env):
    response = upload(env.client, "/api/excel/upload", [("a.txt", b"x")])
    assert response.status_code == 400 and "xlsx" in response.json["error"]


def test_excel_inspect(env):
    load_excel(env)
    response = env.client.post("/api/excel/inspect", json={"sheet": "Sheet"}, headers=auth())
    assert response.status_code == 200
    body = response.json
    assert body["columns"] == ["地块名称", "地块编码", "经度", "纬度", "占地面积"]
    guess = body["guess"]
    assert (guess["code"], guess["area"], guess["lon"], guess["lat"], guess["name"]) == ("地块编码", "占地面积", "经度", "纬度", "地块名称")
    assert len(body["preview"]) == 2 and body["preview"][0]["地块编码"] == A
    assert body["n_rows"] == 2


def test_excel_inspect_requires_upload(env):
    response = env.client.post("/api/excel/inspect", json={}, headers=auth())
    assert response.status_code == 400 and "还没有上传" in response.json["error"]


def test_excel_load_summary(env):
    body = load_ledger(env)
    assert body["mapping"]["code"] == "地块编码"
    assert body["n_rows"] == 2 and body["n_valid_codes"] == 2 and body["n_dup_codes"] == 0
    assert body["n_with_coords"] == 2 and body["n_with_area"] == 2


def test_check_and_export(env):
    spec = load_vector(env)
    env.client.post("/api/vector/load", json={"layers": [{"id": spec["id"]}]}, headers=auth())
    load_ledger(env)
    response = env.client.post("/api/check", json={"threshold": 10}, headers=auth())
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.json
    assert body["threshold"] == pytest.approx(0.10)
    assert {row["code"]: row["status"] for row in body["area_rows"]} == {A: "正常", B: "超阈值"}
    assert {row["code"]: row["status"] for row in body["point_rows"]} == {A: "区内", B: "区内"}

    state = env.client.get("/api/state", headers=auth()).json
    assert state["result"]["stats"]["n_parcels"] == 2
    assert state["settings"]["threshold"] == pytest.approx(0.10)

    downloaded = env.client.get(f"/api/export?t={TOKEN}")
    assert downloaded.status_code == 200
    assert downloaded.data[:2] == b"PK"
    assert "attachment" in downloaded.headers["Content-Disposition"]

    saved = env.client.post("/api/export/save", headers=auth())
    assert saved.status_code == 200, saved.get_data(as_text=True)
    target = Path(saved.json["path"])
    assert target.exists() and target.parent.name == "Downloads" and target.name.startswith("地块面积核对结果_")
    env.client.post("/api/export/save", headers=auth())
    assert len(list(target.parent.glob("地块面积核对结果_*.xlsx"))) == 2      # 不覆盖，加序号


def test_check_before_inputs(env):
    response = env.client.post("/api/check", json={}, headers=auth())
    assert response.status_code == 400 and "请先导入矢量数据" in response.json["error"]


@pytest.mark.parametrize("threshold, message", [("abc", "数字"), (150, "0% 到 100%"), (-5, "0% 到 100%")])
def test_check_rejects_bad_threshold(env, threshold, message):
    spec = load_vector(env)
    env.client.post("/api/vector/load", json={"layers": [{"id": spec["id"]}]}, headers=auth())
    load_ledger(env)
    response = env.client.post("/api/check", json={"threshold": threshold}, headers=auth())
    assert response.status_code == 400 and message in response.json["error"]


def test_export_before_check(env):
    assert env.client.get(f"/api/export?t={TOKEN}").status_code == 400
    assert env.client.post("/api/export/save", headers=auth()).status_code == 400


def test_reset_clears_everything(env):
    spec = load_vector(env)
    env.client.post("/api/vector/load", json={"layers": [{"id": spec["id"]}]}, headers=auth())
    load_ledger(env)
    response = env.client.post("/api/reset", headers=auth())
    assert response.status_code == 200
    assert response.json["vector"] == {"loaded": False} and response.json["excel"] == {"loaded": False}
    assert not env.session.workspace.dir_for("vector").exists()


def test_reset_with_the_same_page_id_keeps_the_data(env):
    # 刷新页面时页面标识没变：数据要留着，不然按一下 F5 前面导入的都没了
    env.client.post("/api/reset", json={"page_id": "page-1"}, headers=auth())
    spec = load_vector(env)
    env.client.post("/api/vector/load", json={"layers": [{"id": spec["id"]}]}, headers=auth())
    again = env.client.post("/api/reset", json={"page_id": "page-1"}, headers=auth())
    assert again.status_code == 200 and again.json["vector"]["loaded"] is True
    # 换个页面标识（新开一个窗口）就从头开始
    other = env.client.post("/api/reset", json={"page_id": "page-2"}, headers=auth())
    assert other.json["vector"] == {"loaded": False}


# ---------- 设置与退出 ----------

def test_settings_are_saved_to_disk(env):
    response = env.client.post("/api/settings", json={"threshold": 0.05, "imagery_token": "abc"}, headers=auth())
    assert response.status_code == 200
    assert response.json["threshold"] == 0.05 and response.json["imagery_token"] == "abc"
    assert load_settings(env.data_dir)["threshold"] == 0.05
    assert env.client.get("/api/state", headers=auth()).json["settings"]["threshold"] == 0.05


def test_settings_reject_bad_values(env):
    response = env.client.post("/api/settings", json={"imagery_url": "ftp://x"}, headers=auth())
    assert response.status_code == 400 and "影像地址" in response.json["error"]
    response = env.client.post("/api/settings", json={"threshold": 2}, headers=auth())
    assert response.status_code == 400
    assert load_settings(env.data_dir)["threshold"] == 0.10          # 没被写坏


# ---------- 退出 ----------

def test_exit_button_shuts_down_at_once(env):
    env.client.post("/api/shutdown", headers=auth())
    assert env.hooks.shutdown_event.is_set()


def test_page_open_for_an_hour_never_exits(env):
    for _ in range(120):                                   # 页面开着用了一小时，每 30 秒报一次到
        env.client.get("/api/ping", headers=auth())
        env.clock.advance(30)
        env.hooks.tick()
    assert not env.hooks.shutdown_event.is_set()


def test_page_closed_and_quiet_for_a_minute_exits(env):
    env.client.post("/api/page-closed", headers=auth())
    env.clock.advance(59)
    env.hooks.tick()
    assert not env.hooks.shutdown_event.is_set()
    env.clock.advance(2)
    env.hooks.tick()
    assert env.hooks.shutdown_event.is_set()


def test_page_reopened_within_a_minute_cancels_exit(env):
    env.client.post("/api/page-closed", headers=auth())
    env.clock.advance(30)
    env.client.get("/api/state", headers=auth())            # 页面又打开了
    env.clock.advance(30)
    env.hooks.tick()
    assert not env.hooks.shutdown_event.is_set()


def test_no_request_for_long_exits_even_without_close_notice(env):
    # 浏览器崩溃、被强行结束时发不出关闭通知：接口一直没有动静也要退出
    env.clock.advance(600)
    env.hooks.tick()
    assert not env.hooks.shutdown_event.is_set()            # 满 10 分钟只是起疑，先等一等
    env.clock.advance(RuntimeHooks.IDLE_GRACE - 1)
    env.hooks.tick()
    assert not env.hooks.shutdown_event.is_set()
    env.clock.advance(2)
    env.hooks.tick()
    assert env.hooks.shutdown_event.is_set()


def test_heartbeat_during_the_grace_period_keeps_program_alive(env):
    env.clock.advance(700)
    env.hooks.tick()                                       # 已经超过 10 分钟没有动静
    env.client.get("/api/ping", headers=auth())            # 这时页面的心跳到了
    env.clock.advance(700)
    env.hooks.tick()
    assert not env.hooks.shutdown_event.is_set()            # 从头再等 10 分钟，不会接着上次的算


def test_watcher_thread_stops_the_program_on_its_own():
    hooks = RuntimeHooks()
    hooks.TICK, hooks.IDLE_WAIT, hooks.IDLE_GRACE = 0.02, 0.3, 0.2
    hooks.start()
    for _ in range(15):                                    # 页面开着时每 0.1 秒报一次到
        hooks.on_activity()
        time.sleep(0.1)
    assert not hooks.shutdown_event.is_set()
    assert hooks.shutdown_event.wait(3)                    # 报到一停，自己退出


def test_awake_clock_runs():
    # 退出计时用“电脑醒着的时间”：睡眠、休眠的时间不算，合盖一晚醒来后程序还在
    first = awake_time()
    time.sleep(0.1)
    assert awake_time() - first >= 0.02


# ---------- settings 模块 ----------

def test_settings_defaults_and_validation(tmp_path):
    assert load_settings(tmp_path) == DEFAULT_SETTINGS
    with pytest.raises(ValueError, match="影像地址"):
        validate_settings({"imagery_url": "https://x/{z}/{x}"})       # 缺 {y}
    with pytest.raises(ValueError, match="最大级别"):
        validate_settings({"imagery_max_native_zoom": 30})
    with pytest.raises(ValueError, match="阈值"):
        validate_settings({"threshold": 1})
    assert validate_settings({"threshold": "0.2", "imagery_max_native_zoom": "18"})["threshold"] == 0.2


def test_settings_corrupt_file_falls_back(tmp_path):
    (tmp_path / "settings.json").write_text("{坏了", encoding="utf-8")
    assert load_settings(tmp_path) == DEFAULT_SETTINGS
    (tmp_path / "settings.json").write_text('{"threshold": 5}', encoding="utf-8")
    assert load_settings(tmp_path) == DEFAULT_SETTINGS                 # 值不合法也回到默认
    saved = save_settings(tmp_path, {"threshold": 0.15})
    assert saved["threshold"] == 0.15 and load_settings(tmp_path)["threshold"] == 0.15
