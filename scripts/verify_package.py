"""在打包好的 exe 上跑一遍完整流程，确认产物能用。

用法（在项目根目录）：
    .venv/Scripts/python.exe scripts/verify_package.py

脚本自己启动 dist 里的 exe，从 instance.json 里读访问令牌（不打印），
然后依次检查：服务能响应、网页和静态文件能取到、能读 GDB、能读 Excel、
能核对、能导出。跑完把 exe 关掉。

样例数据默认在项目根目录的 样例\ 下；不在那儿的话，用环境变量指过去：
    set DKCHECK_SAMPLES=D:\某个地方\样例
没有样例数据时，依赖样例的那几项（矢量、Excel、核对、导出）会标成「跳过」，
不算失败——exe 本身能不能跑起来照样验。
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "dist" / "地块面积核对工具" / "地块面积核对工具.exe"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "地块面积核对工具"
SAMPLES = Path(os.environ.get("DKCHECK_SAMPLES") or (ROOT / "样例"))
PORT = 18799

results: list[tuple[str, bool, str]] = []
skipped: list[tuple[str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'通过' if ok else '失败'}] {name}" + (f" —— {detail}" if detail else ""), flush=True)
    return ok


def skip(name: str, detail: str = "") -> None:
    """没做这项检查（比如没有样例数据），不算失败。"""
    skipped.append((name, detail))
    print(f"[跳过] {name}" + (f" —— {detail}" if detail else ""), flush=True)


def finish(proc: subprocess.Popen, token: str) -> int:
    """关掉 exe，汇总结果，返回退出码。"""
    base = f"http://127.0.0.1:{PORT}"
    try:
        request = urllib.request.Request(f"{base}/api/shutdown", data=b"{}",
                                         headers={"X-App-Token": token, "Content-Type": "application/json"},
                                         method="POST")
        urllib.request.urlopen(request, timeout=10)
    except OSError:
        pass
    try:
        proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()
    check("退出程序", proc.poll() is not None, f"退出码 {proc.returncode}")
    failed = [r for r in results if not r[1]]
    print(f"\n合计 {len(results)} 项，失败 {len(failed)} 项，跳过 {len(skipped)} 项")
    for name, detail in skipped:
        print(f"  跳过：{name} —— {detail}")
    for name, _, detail in failed:
        print(f"  失败：{name} —— {detail}")
    return 1 if failed else 0


def read_token(port: int) -> str | None:
    try:
        info = json.loads((DATA_DIR / "instance.json").read_text("utf-8"))
        return str(info["token"]) if int(info["port"]) == port else None
    except (OSError, ValueError, KeyError):
        return None


def _read(response) -> bytes:
    return response.read()


def get(url: str, token: str, raw: bool = False):
    req = urllib.request.Request(url, headers={"X-App-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            payload = _read(resp)
    except urllib.error.HTTPError as exc:
        raise _with_detail(exc) from None
    return payload if raw else json.loads(payload.decode("utf-8"))


def post_json(url: str, token: str, body: dict, raw: bool = False):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"X-App-Token": token, "Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            payload = _read(resp)
    except urllib.error.HTTPError as exc:
        raise _with_detail(exc) from None
    return payload if raw else json.loads(payload.decode("utf-8"))


def _with_detail(exc: urllib.error.HTTPError) -> urllib.error.HTTPError:
    """把接口返回的 JSON 错误说明附到异常上，脚本好打印。"""
    try:
        body = exc.read().decode("utf-8", "replace")
        detail = json.loads(body).get("error", body)
    except Exception:  # noqa: BLE001
        detail = ""
    exc.detail = detail
    return exc


def post_multipart(url: str, token: str, files: list[tuple[str, str, bytes]], fields: list[tuple[str, str]] | None = None):
    """files 是 (表单字段名, 文件名, 内容)；fields 是普通文本字段。"""
    boundary = uuid.uuid4().hex
    buf = io.BytesIO()
    for name, value in fields or []:
        buf.write(f"--{boundary}\r\n".encode())
        buf.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        buf.write(value.encode("utf-8") + b"\r\n")
    for field, filename, content in files:
        buf.write(f"--{boundary}\r\n".encode())
        buf.write(f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'.encode())
        buf.write(b"Content-Type: application/octet-stream\r\n\r\n")
        buf.write(content + b"\r\n")
    buf.write(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        url, data=buf.getvalue(),
        headers={"X-App-Token": token, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read().decode("utf-8"))



def main() -> int:
    if not EXE.is_file():
        print(f"找不到 {EXE}，请先运行 .\\build.ps1")
        return 2

    print(f"启动 {EXE} ...")
    # 上一次跑留下的 instance.json 还在，得等新实例写出新令牌
    stale = read_token(PORT)
    proc = subprocess.Popen(
        [str(EXE), "--no-browser", "--port", str(PORT)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    token = None
    deadline = time.time() + 90
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
                check("exe 启动", False, f"进程提前退出（代码 {proc.returncode}）{out[:400]}")
                return 1
            current = read_token(PORT)
            if current and current != stale:
                token = current
                break
            time.sleep(0.3)
        if not token:
            check("exe 启动", False, "90 秒内没写出新的 instance.json")
            return 1
        check("exe 启动", True, f"端口 {PORT}")

        base = f"http://127.0.0.1:{PORT}"

        try:
            ping = get(f"{base}/api/ping", token)
            check("/api/ping", ping.get("ok") is True, f"版本 {ping.get('version')}")
        except (urllib.error.URLError, OSError) as exc:
            check("/api/ping", False, getattr(exc, "detail", "") or str(exc))
            return 1

        try:
            html = get(f"{base}/", token, raw=True)
            check("首页", b"__STAMP__" not in html and len(html) > 500, f"{len(html)} 字节")
        except (urllib.error.URLError, OSError) as exc:
            check("首页", False, str(exc))

        for asset in ("static/js/app.js", "static/js/map.js", "static/js/api.js",
                      "static/css/app.css", "static/leaflet/leaflet.js", "static/leaflet/leaflet.css"):
            try:
                blob = get(f"{base}/{asset}", token, raw=True)
                check(f"静态文件 {asset}", len(blob) > 100, f"{len(blob)} 字节")
            except (urllib.error.URLError, OSError) as exc:
                check(f"静态文件 {asset}", False, str(exc))

        try:
            get(f"{base}/api/state", "wrong-token")
            check("令牌校验", False, "错误令牌居然通过了")
        except urllib.error.HTTPError as exc:
            check("令牌校验", exc.code == 401, f"HTTP {exc.code}")

        # ---- 矢量：上传整个 GDB 文件夹 ----
        gdb = SAMPLES / "141000.gdb"
        if not SAMPLES.is_dir():
            skip("样例数据", f"没有样例目录 {SAMPLES}，跳过矢量、Excel、核对、导出这四项验收"
                             "（可用环境变量 DKCHECK_SAMPLES 指向别的样例目录）")
            return finish(proc, token)
        if not gdb.is_dir():
            check("样例 GDB", False, f"找不到 {gdb}")
            return finish(proc, token)
        gdb_files = [(p.name, p.read_bytes()) for p in sorted(gdb.iterdir()) if p.is_file()]
        try:
            listing = post_multipart(
                f"{base}/api/vector/upload", token,
                files=[("files", name, data) for name, data in gdb_files],
                fields=[("paths", f"141000.gdb/{name}") for name, _ in gdb_files],
            )
            specs = listing.get("specs") or []
            check("上传 GDB 并扫描图层", bool(specs), f"{len(specs)} 个图层")
            if not specs:
                return 1
            print("     图层：" + "；".join(f"{s.get('name')}（{s.get('features')} 个要素，{s.get('crs', {}).get('label')}）" for s in specs))
        except (urllib.error.URLError, OSError) as exc:
            check("上传 GDB 并扫描图层", False, getattr(exc, "detail", "") or str(exc))
            return 1

        # ---- 载入矢量（这一步真正走 pyogrio/GDAL，验证 DLL 打包正确）----
        selections = []
        for spec in specs:
            geom = (spec.get("geometry_type") or "").lower()
            if spec.get("is_polygon") and ("polygon" in geom or "surface" in geom):
                selections.append({"id": spec["id"], "code_source": "field", "code_field": spec.get("code_field")})
        try:
            started = time.time()
            summary = post_json(f"{base}/api/vector/load", token, {"layers": selections})
            check("载入矢量（GDAL 读 GDB）", summary.get("loaded") is True,
                  f"{summary.get('n_parcels')} 个地块，用时 {time.time() - started:.1f} 秒")
        except (urllib.error.URLError, OSError) as exc:
            check("载入矢量（GDAL 读 GDB）", False, getattr(exc, "detail", "") or str(exc))
            return 1

        try:
            geojson = get(f"{base}/api/vector/geojson", token, raw=True)
            data = json.loads(geojson.decode("utf-8"))
            check("地图 GeoJSON", data.get("type") == "FeatureCollection" and len(data["features"]) > 0,
                  f"{len(data.get('features', []))} 个要素，{len(geojson) // 1024} KB")
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            check("地图 GeoJSON", False, str(exc))

        # ---- Excel ----
        xlsx = SAMPLES / "地块信息.xlsx"
        if not xlsx.is_file():
            skip("Excel 样例", f"找不到 {xlsx}，跳过 Excel、核对、导出这三项验收")
            return finish(proc, token)
        try:
            sheets = post_multipart(f"{base}/api/excel/upload", token,
                                    files=[("file", xlsx.name, xlsx.read_bytes())])
            names = [s["name"] for s in sheets.get("sheets", [])]
            check("上传 Excel", bool(names), f"工作表 {names}")
            inspect = post_json(f"{base}/api/excel/inspect", token, {"sheet": names[0]})
            guess = inspect.get("guess", {})
            check("Excel 列识别", all(guess.get(role) for role in ("code", "area", "lon", "lat")),
                  json.dumps({k: guess.get(k) for k in ("code", "area", "lon", "lat")}, ensure_ascii=False))
            ledger = post_json(f"{base}/api/excel/load", token, {"sheet": names[0]})
            check("载入 Excel", ledger.get("loaded") is True, f"{ledger.get('n_rows')} 行")
        except (urllib.error.URLError, OSError) as exc:
            check("上传 Excel", False, getattr(exc, "detail", "") or str(exc))
            return 1

        # ---- 核对 ----
        try:
            result = post_json(f"{base}/api/check", token, {"threshold": 10})
            stats = result.get("stats", {})
            check("核对", bool(result.get("area_rows")), json.dumps(stats, ensure_ascii=False)[:200])
        except (urllib.error.URLError, OSError) as exc:
            check("核对", False, getattr(exc, "detail", "") or str(exc))
            return 1

        # ---- 导出 ----
        try:
            blob = get(f"{base}/api/export", token, raw=True)
            with zipfile.ZipFile(io.BytesIO(blob)) as book:
                names = book.namelist()
            check("导出 Excel", blob[:2] == b"PK" and len(names) >= 5,
                  f"{len(blob) // 1024} KB，{len(names)} 个工作表：{[n for n in names if n.startswith('xl/worksheets/')]}")
        except (urllib.error.URLError, OSError, zipfile.BadZipFile) as exc:
            check("导出 Excel", False, getattr(exc, "detail", "") or str(exc))

        return finish(proc, token)
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
