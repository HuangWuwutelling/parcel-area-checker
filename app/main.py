"""程序入口：单实例、启动本地服务、打开界面、退出。

用法：
    python -m app.main                 正常启动（自动选端口，打开界面）
    python -m app.main --no-browser    只启动服务，不开界面（调试和自动化测试用）
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import winreg
from pathlib import Path

from waitress import serve

from app.server import APP_NAME, APP_VERSION, RuntimeHooks, Session, create_app
from app.settings import load_settings
from app.workspace import Workspace

log = logging.getLogger(__name__)

INSTANCE_FILE = "instance.json"


def is_frozen() -> bool:
    """是不是 PyInstaller 打包后的 exe。"""
    return bool(getattr(sys, "frozen", False))


def resource_path(relative: str) -> Path:
    """资源文件（网页等）所在的目录。打包后在内置目录里，开发时在项目根目录。"""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative


def app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(log_dir / "app.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    if not is_frozen():
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def page_url(port: int, token: str) -> str:
    return f"http://127.0.0.1:{port}/?t={token}"


def _local_request(url: str, token: str, timeout: float = 2.0):
    """访问本机接口。显式禁用代理，免得被系统代理设置拦住。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"X-App-Token": token})
    return opener.open(request, timeout=timeout)


def find_running_instance(data_dir: Path) -> dict | None:
    """如果程序已经在运行，返回它的信息（端口、令牌），否则返回 None。"""
    try:
        info = json.loads((data_dir / INSTANCE_FILE).read_text("utf-8"))
        port, token = int(info["port"]), str(info["token"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        with _local_request(f"http://127.0.0.1:{port}/api/ping", token) as response:
            if response.status == 200:
                return {"port": port, "token": token}
    except OSError:
        return None
    return None


def find_edge() -> str | None:
    """找 Edge 浏览器的可执行文件。"""
    roots = [os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
             os.environ.get("PROGRAMFILES", r"C:\Program Files"),
             os.environ.get("LOCALAPPDATA", "")]
    for root in roots:
        if root:
            candidate = Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.is_file():
                return str(candidate)
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as key:
            value, _ = winreg.QueryValueEx(key, None)
    except OSError:
        return None
    return value if value and Path(value).is_file() else None


def open_window(url: str) -> bool:
    """用 Edge 的应用模式打开界面（没有地址栏，像独立软件）；找不到 Edge 就用默认浏览器。"""
    edge = find_edge()
    if edge:
        try:
            subprocess.Popen([edge, f"--app={url}", "--window-size=1440,900"], close_fds=True)
            return True
        except OSError:
            log.warning("启动 Edge 失败，改用默认浏览器", exc_info=True)
    return webbrowser.open_new_tab(url)


def show_message(text: str, title: str = APP_NAME, icon: int = 0x40) -> None:
    """弹一个系统对话框（只在 Windows 上有效）。0x40 信息，0x10 错误。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, icon | 0x1000)  # 0x1000：置顶
    except Exception:  # noqa: BLE001 —— 弹不出对话框也不影响主流程
        pass


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--port", type=int, default=0, help="本地服务端口，默认自动选择")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开界面")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    return parser.parse_args(argv)


def run(args: argparse.Namespace, data_dir: Path) -> int:
    data_dir.mkdir(parents=True, exist_ok=True)

    # 已经在运行：只新开一个页面
    if not args.port:
        existing = find_running_instance(data_dir)
        if existing:
            log.info("程序已在运行（端口 %s），新开一个页面", existing["port"])
            open_window(page_url(existing["port"], existing["token"]))
            return 0

    workspace = Workspace(data_dir / "work")
    workspace.clear()                      # 上次异常退出留下的临时文件
    token = secrets.token_urlsafe(24)
    port = args.port or free_port()
    hooks = RuntimeHooks()
    hooks.start()                        # 后台看着计时：页面没了就退出
    session = Session(workspace, load_settings(data_dir), data_dir)
    app = create_app(session, token, resource_path("web"), hooks)

    marker = data_dir / INSTANCE_FILE
    marker.write_text(json.dumps({"port": port, "token": token, "pid": os.getpid()}), encoding="utf-8")

    server = threading.Thread(
        target=serve, kwargs={"app": app, "host": "127.0.0.1", "port": port, "threads": 6, "_quiet": True},
        daemon=True,
    )
    server.start()
    wait_until_ready(port, token)

    url = page_url(port, token)
    log.info("本地服务已启动：%s", f"http://127.0.0.1:{port}/")
    if args.no_browser:
        log.warning("界面地址：%s", url)
    elif not open_window(url):
        show_message(f"没能自动打开界面。\n\n请打开浏览器，把下面的地址粘贴到地址栏：\n{url}", icon=0x40)

    try:
        hooks.shutdown_event.wait()
    except KeyboardInterrupt:
        pass

    workspace.clear()
    try:
        if json.loads(marker.read_text("utf-8")).get("token") == token:
            marker.unlink()
    except (OSError, ValueError, AttributeError):
        pass
    log.info("程序退出")
    return 0


def wait_until_ready(port: int, token: str, timeout: float = 20.0) -> None:
    """等服务真正能响应再打开界面，最多等 timeout 秒。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with _local_request(f"http://127.0.0.1:{port}/api/ping", token, timeout=1.0) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError("本地服务没能启动，请查看日志或重启电脑后再试")
        time.sleep(0.1)


def main(argv=None) -> int:
    args = parse_args(argv)
    data_dir = app_data_dir()
    try:
        setup_logging(data_dir / "logs")
    except OSError:
        pass
    try:
        return run(args, data_dir)
    except Exception as exc:  # noqa: BLE001 —— 启动阶段的任何错误都要让用户看到
        log.exception("程序启动失败")
        if is_frozen():
            show_message(f"程序启动失败：{exc}\n\n日志目录：{data_dir / 'logs'}", icon=0x10)
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
