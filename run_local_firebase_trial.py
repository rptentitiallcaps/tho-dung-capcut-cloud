#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_local_firebase_trial.py — Bộ Khởi Chạy Desktop (EXE Backend) cho Thợ Dựng — CapCut Cloud
============================================================================================
Hỗ trợ liền mạch 2 chế độ vận hành thông qua `cloud_config.json` (hoặc tham số dòng lệnh):
  1. `mode = "local_simulator"` (Mặc định trước khi deploy lên Firebase):
     - Chạy đồng thời **Simulated Firebase Hosting + Cloud Functions (`127.0.0.1:18980`)**
       (kiểm tra kho 1.000 SHA-256 License Keys + Fingerprint Transaction) và **Local Bridge (`127.0.0.1:18936`)**.
  2. `mode = "production"` (Sau khi deploy lên Firebase thật):
     - Chỉ khởi động **Local Bridge (`127.0.0.1:18936`)** trên máy người dùng trỏ thẳng tới
       `https://<project>.web.app/api/cloud` và mở cửa sổ giao diện Cloud App (`https://<project>.web.app/`).

Tối ưu cho bản `.exe` người dùng cuối (`pythonw.exe` không cửa sổ đen):
  - Đưa đầy đủ `client_engine/` (hoặc `Tho_Dung_Standalone/`), `local_bridge/`, `functions/` vào `sys.path` ngay từ đầu.
  - Tự động chuyển hướng log ra `output_capcut/thodung_cloud.log` khi chạy ẩn dưới `pythonw.exe` và hiển thị hộp thoại
    báo lỗi trực quan nếu gặp sự cố môi trường.
  - Tự động giải phóng tiến trình cũ & tự chọn cổng rảnh nếu cổng mặc định bị chiếm.
  - Tự động gắn biểu tượng Taskbar `thodung_icon.ico` và tự tắt ngầm sau khi người dùng đóng cửa sổ ứng dụng.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

TRIAL_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = TRIAL_DIR / "public"
FUNCTIONS_DIR = TRIAL_DIR / "functions"
BRIDGE_DIR = TRIAL_DIR / "local_bridge"
_BUNDLED_ENGINE_DIR = TRIAL_DIR / "client_engine"
ENGINE_DIR = _BUNDLED_ENGINE_DIR if _BUNDLED_ENGINE_DIR.is_dir() else (TRIAL_DIR.parent / "Tho_Dung_Standalone")
CONFIG_PATH = TRIAL_DIR / "cloud_config.json"


def _setup_windowless_logging() -> Path:
    """Đảm bảo an toàn tuyệt đối khi chạy bằng `pythonw.exe` từ `ThoDungCloud.exe` (`stdout`/`stderr` = None)."""
    log_dir = TRIAL_DIR / "output_capcut"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "thodung_cloud.log"
    if sys.stdout is None or sys.stderr is None:
        log_fp = open(log_path, "a", encoding="utf-8", buffering=1, errors="replace")
        if sys.stdout is None:
            sys.stdout = log_fp
        if sys.stderr is None:
            sys.stderr = log_fp
    else:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass
    return log_path


def _show_fatal_error_box(message: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, "Thợ Dựng — CapCut Cloud (Lỗi khởi động)", 0x10)
        except Exception:
            pass


LOG_FILE_PATH = _setup_windowless_logging()

# BẮT BUỘC nạp cả ENGINE_DIR (`client_engine` / `Tho_Dung_Standalone`), BRIDGE_DIR và FUNCTIONS_DIR trước khi import!
for p_dir in (FUNCTIONS_DIR, BRIDGE_DIR, ENGINE_DIR):
    if str(p_dir) not in sys.path:
        sys.path.insert(0, str(p_dir))

try:
    from bridge_server import start_bridge_server, td_mod  # noqa: E402
    from main import (  # noqa: E402
        GoogleSheetCloudBackend,
        LocalJsonFirestoreBackend,
        _require_admin_access,
        dispatch_cloud_request,
    )
except Exception as _imp_err:
    _tb = traceback.format_exc()
    print(_tb, flush=True)
    if __name__ == "__main__":
        _show_fatal_error_box(f"Không thể nạp các phân hệ lõi của Thợ Dựng Cloud:\n{_imp_err}\n\nChi tiết xem tại:\n{LOG_FILE_PATH}")
    raise


def load_cloud_launcher_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "mode": "sheet_cloud",
        "google_sheet_cloud_url": "",
        "admin_passcode": "admin123",
        "disable_admin": False,
        "cloud_port": 18980,
        "admin_cloud_port": 18990,
        "bridge_port": 18936,
    }
    if CONFIG_PATH.is_file():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def _init_runtime_cloud_backend() -> Any:
    cfg = load_cloud_launcher_config()
    sheet_url = str(cfg.get("google_sheet_cloud_url") or os.environ.get("THODUNG_SHEET_CLOUD_URL") or "").strip()
    if sheet_url:
        return GoogleSheetCloudBackend(sheet_url, admin_passcode=str(cfg.get("admin_passcode") or "admin123"))
    sim_db_p = TRIAL_DIR / ".local_cloud_state.json"
    return LocalJsonFirestoreBackend(sim_db_p)


SIM_DB_PATH = TRIAL_DIR / ".local_cloud_state.json"
CLOUD_BACKEND = _init_runtime_cloud_backend()
ACTIVE_BRIDGE_PORT: int = 18936


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class SimulatedFirebaseHostingHandler(BaseHTTPRequestHandler):
    """Mô phỏng Firebase Hosting + Cloud Functions Rewrite (`/api/cloud/**` -> `thodung_cloud_api`)."""

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-License-Key-Hash, X-Machine-Fingerprint, X-Local-Hw-Seal, X-Admin-Passcode",
        )
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_cors()
            self.end_headers()
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route == "/__/firebase/init.json":
            self._send_json({"mode": "sheet_cloud"})
            return

        if route == "/firebase-config.js":
            dyn_js = (
                "window.THODUNG_ENV = {\n"
                f'  localBridgeUrl: "http://127.0.0.1:{ACTIVE_BRIDGE_PORT}",\n'
                '  cloudApiBase: "/api/cloud"\n'
                "};\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(dyn_js)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(dyn_js)
            return

        admin_blocked = bool(load_cloud_launcher_config().get("disable_admin")) or not (PUBLIC_DIR / "admin.html").is_file()

        if route == "/api/cloud" or route.startswith("/api/cloud/"):
            if route == "/api/cloud/health" and not admin_blocked:
                td_mod.LAST_PING_TIME = time.time()
            if route.startswith("/api/cloud/admin/"):
                if admin_blocked:
                    self._send_json({"ok": False, "error": "Trang Quản trị không khả dụng trên bản phân phối Người dùng."}, status=403)
                    return
                td_mod.LAST_PING_TIME = time.time()
            code, resp = dispatch_cloud_request(
                method="GET",
                path=route,
                headers=dict(self.headers),
                body=None,
                backend=CLOUD_BACKEND,
            )
            if route == "/api/cloud/health" and isinstance(resp, dict):
                resp = dict(resp)
                resp["adminEnabled"] = (not admin_blocked)
            self._send_json(resp, status=code)
            return

        rel = route.lstrip("/") or "index.html"
        if rel.lower() == "admin.html":
            if admin_blocked:
                self._send_json({"ok": False, "error": "Trang Quản trị đã được loại bỏ khỏi phiên bản Người dùng."}, status=403)
                return
            td_mod.LAST_PING_TIME = time.time()
        cand = (PUBLIC_DIR / rel).resolve()
        if not str(cand).startswith(str(PUBLIC_DIR.resolve())) or not cand.is_file():
            cand = PUBLIC_DIR / "index.html"

        data = cand.read_bytes()
        ctype, _ = mimetypes.guess_type(str(cand))
        ext = cand.suffix.lower()
        if ext == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif ext == ".html":
            ctype = "text/html; charset=utf-8"
        elif ext == ".json":
            ctype = "application/json; charset=utf-8"
        elif ext == ".ico":
            ctype = "image/x-icon"
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        global CLOUD_BACKEND
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        admin_blocked = bool(load_cloud_launcher_config().get("disable_admin")) or not (PUBLIC_DIR / "admin.html").is_file()

        if route == "/api/cloud" or route.startswith("/api/cloud/"):
            if route.startswith("/api/cloud/admin/"):
                if admin_blocked:
                    self._send_json({"ok": False, "error": "Trang Quản trị không khả dụng trên bản phân phối Người dùng."}, status=403)
                    return
                td_mod.LAST_PING_TIME = time.time()

            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                body = {}

            # Route Admin đặc biệt: Kết nối Google Sheet Cloud & Nạp kho 1.000 Key ngay lập tức
            if route == "/api/cloud/admin/init_sheet_cloud":
                try:
                    _require_admin_access(dict(self.headers), body, CLOUD_BACKEND)
                    sheet_url = str(body.get("sheet_cloud_url") or "").strip()
                    if not sheet_url.startswith("https://script.google.com/"):
                        self._send_json({"ok": False, "error": "Vui lòng dán đúng URL Web App (`https://script.google.com/macros/s/.../exec`)."}, status=400)
                        return
                    cur_org = CLOUD_BACKEND.get_org_policy()
                    adm_pass = str(body.get("adminPasscode") or cur_org.get("adminPasscode") or "admin123").strip()
                    init_pol = {
                        "allowedDomains": body.get("allowedDomains") if isinstance(body.get("allowedDomains"), list) else cur_org.get("allowedDomains", []),
                        "allowedEmails": body.get("allowedEmails") if isinstance(body.get("allowedEmails"), list) else cur_org.get("allowedEmails", []),
                        "adminEmails": body.get("adminEmails") if isinstance(body.get("adminEmails"), list) else cur_org.get("adminEmails", []),
                        "adminSecret": adm_pass,
                    }
                    gs_backend = GoogleSheetCloudBackend(sheet_url, admin_passcode=adm_pass)
                    seed_res = gs_backend.seed_pool_1000_to_sheet(local_state_file=SIM_DB_PATH, org_policy_init=init_pol)

                    cfg_now = load_cloud_launcher_config()
                    cfg_now["google_sheet_cloud_url"] = sheet_url
                    cfg_now["admin_passcode"] = adm_pass
                    CONFIG_PATH.write_text(json.dumps(cfg_now, indent=2, ensure_ascii=False), encoding="utf-8")
                    CLOUD_BACKEND = gs_backend
                    self._send_json({"ok": True, "mode": gs_backend.mode, **seed_res})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
                return

            code, resp = dispatch_cloud_request(
                method="POST",
                path=route,
                headers=dict(self.headers),
                body=body,
                backend=CLOUD_BACKEND,
            )
            self._send_json(resp, status=code)
            return
        self._send_json({"ok": False, "error": f"Route not found: {route}"}, status=404)


def _is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _find_free_port(preferred: int, avoid_port: int = -1) -> int:
    for offset in range(0, 30):
        cand = preferred + offset
        if cand == avoid_port:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", cand))
                return cand
            except OSError:
                continue
    return preferred


def _release_existing_ports(ports: Iterable[int], bridge_port: int) -> None:
    """Đóng tiến trình Thợ Dựng cũ nếu đang chiếm cổng để người dùng nhấp đúp `.exe` mở lại luôn mượt."""
    port_list = [int(p) for p in ports if int(p) > 0]
    if not any(_is_port_in_use(p) for p in port_list):
        return

    try:
        req = urllib.request.Request(f"http://127.0.0.1:{bridge_port}/api/shutdown", data=b"{}", method="POST")
        urllib.request.urlopen(req, timeout=0.6)
    except Exception:
        pass

    if os.name == "nt":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            net_out = subprocess.check_output(
                ["netstat", "-ano"],
                text=True,
                errors="replace",
                creationflags=no_win,
            )
            pids_to_kill = set()
            for ln in net_out.splitlines():
                if "LISTENING" not in ln:
                    continue
                for p in port_list:
                    if f"127.0.0.1:{p} " in ln or f"0.0.0.0:{p} " in ln:
                        tok = ln.strip().split()[-1]
                        if tok.isdigit() and int(tok) != os.getpid():
                            pids_to_kill.add(tok)
            for pid in pids_to_kill:
                subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True, creationflags=no_win)
        except Exception:
            pass
    time.sleep(0.45)


def _start_cloud_window_branding(cloud_port: int) -> None:
    """Tự động gắn Icon `thodung_icon.ico` + tên ứng dụng lên thanh Taskbar của cửa sổ `--app`."""
    if os.name != "nt":
        return
    ico_path = TRIAL_DIR / "thodung_icon.ico"
    exe_path = TRIAL_DIR / "ThoDungCloud.exe"
    set_fn = getattr(td_mod, "_set_window_aumid_and_icon_win32", None)
    if not ico_path.is_file() or not callable(set_fn):
        return

    def _worker() -> None:
        from ctypes import wintypes as wt

        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ThoDung.CapCut.Cloud")
        except Exception:
            pass

        u32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        styled_hwnds = set()

        for _ in range(80):
            found_any = False

            def _cb(hwnd, lparam):
                if not u32.IsWindowVisible(hwnd):
                    return True
                length = u32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                t_low = (buf.value or "").strip().lower()
                if (
                    ("thợ dựng" in t_low and "capcut" in t_low)
                    or ("tho dung" in t_low and "capcut" in t_low)
                    or f"127.0.0.1:{cloud_port}" in t_low
                ):
                    cls_buf = ctypes.create_unicode_buffer(128)
                    u32.GetClassNameW(hwnd, cls_buf, 128)
                    if "chrome_widgetwin" in (cls_buf.value or "").lower():
                        if int(hwnd) not in styled_hwnds or "edge" in t_low or "127.0.0.1" in t_low:
                            set_fn(int(hwnd), ico_path, exe_path, "Thợ Dựng — CapCut Cloud")
                            styled_hwnds.add(int(hwnd))
                        nonlocal found_any
                        found_any = True
                return True

            try:
                u32.EnumWindows(WNDENUMPROC(_cb), 0)
            except Exception:
                pass
            time.sleep(0.25 if not found_any else 1.0)

    threading.Thread(target=_worker, daemon=True).start()


def _close_existing_cloud_app_windows(cloud_port: int) -> int:
    """
    Đóng sạch cửa sổ giao diện `--app` cũ của Thợ Dựng (tránh tồn tại 2 cửa sổ sau khi cập nhật OTA
    hoặc khi mở lại `ThoDungCloud.exe`), tuyệt đối không chạm vào cửa sổ Quản trị Admin hay trình duyệt thường.
    """
    if os.name != "nt":
        return 0
    try:
        from ctypes import wintypes as wt

        u32 = ctypes.windll.user32
        WM_CLOSE = 0x0010
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        matched_hwnds = []

        def _enum_cb(hwnd, lparam):
            if not u32.IsWindowVisible(hwnd):
                return True
            length = u32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            u32.GetWindowTextW(hwnd, buf, length + 1)
            t_low = (buf.value or "").strip().lower()
            if "quản trị" in t_low or "quan tri" in t_low or "admin" in t_low:
                return True
            if (
                ("thợ dựng" in t_low and "capcut" in t_low)
                or ("tho dung" in t_low and "capcut" in t_low)
                or f"127.0.0.1:{cloud_port}" in t_low
            ):
                cls_buf = ctypes.create_unicode_buffer(128)
                u32.GetClassNameW(hwnd, cls_buf, 128)
                if "chrome_widgetwin" in (cls_buf.value or "").lower():
                    matched_hwnds.append(int(hwnd))
            return True

        u32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        for h in matched_hwnds:
            try:
                u32.PostMessageW(h, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if matched_hwnds:
            deadline = time.time() + 1.2
            while time.time() < deadline:
                if not any(u32.IsWindow(h) for h in matched_hwnds):
                    break
                time.sleep(0.08)
        return len(matched_hwnds)
    except Exception:
        return 0


def _open_cloud_app_window(url: str, cloud_port: int) -> Optional[subprocess.Popen]:
    _start_cloud_window_branding(cloud_port)
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    prof = TRIAL_DIR / ".thodung_cloud_profile"
    try:
        default_dir = prof / "Default"
        default_dir.mkdir(parents=True, exist_ok=True)
        pref_file = default_dir / "Preferences"
        prefs = {}
        if pref_file.exists():
            try:
                prefs = json.loads(pref_file.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                prefs = {}
        prefs["translate"] = {"enabled": False}
        prefs["translate_blocked_languages"] = ["vi", "en"]
        pref_file.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    # Tính vị trí & kích thước khớp Bay 3 (1145, 115, 1311x1221 trên 2560x1440) theo object-fit: cover cho mọi tỉ lệ màn hình
    win_x, win_y, win_w, win_h = 1145, 115, 1311, 1221
    try:
        import ctypes
        from ctypes import wintypes
        _u32 = ctypes.windll.user32
        _sw, _sh = int(_u32.GetSystemMetrics(0)), int(_u32.GetSystemMetrics(1))
        _wa = wintypes.RECT()
        _ok_wa = bool(_u32.SystemParametersInfoW(0x0030, 0, ctypes.byref(_wa), 0))
        _wl, _wt, _wr, _wb = (_wa.left, _wa.top, _wa.right, _wa.bottom) if _ok_wa else (0, 0, _sw, _sh)
        if _sw >= 640 and _sh >= 480:
            _sc = max(_sw / 2560.0, _sh / 1440.0)
            _ox = (_sw - 2560.0 * _sc) * 0.5
            _oy = (_sh - 1440.0 * _sc) * 0.5
            _ww, _wh = max(640, _wr - _wl), max(480, _wb - _wt)
            win_w = max(min(1200, _ww - 16), min(int(round(1311.0 * _sc)), _ww - 8))
            win_h = max(min(680, _wh - 16), min(int(round(1221.0 * _sc)), _wh - 8))
            win_x = max(_wl + 4, min(int(round(_ox + 1145.0 * _sc)), _wr - win_w - 4))
            win_y = max(_wt + 4, min(int(round(_oy + 115.0 * _sc)), _wb - win_h - 4))
    except Exception:
        pass

    for exe in candidates:
        if exe.is_file():
            try:
                return subprocess.Popen([
                    str(exe),
                    f"--app={url}",
                    f"--window-size={win_w},{win_h}",
                    f"--window-position={win_x},{win_y}",
                    f"--user-data-dir={prof}",
                    "--no-first-run",
                    "--disable-translate",
                    "--disable-features=Translate,TranslateUI,EdgeTranslate,msTranslate",
                ])
            except Exception:
                continue

    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    return None


def main() -> None:
    global ACTIVE_BRIDGE_PORT
    cfg = load_cloud_launcher_config()
    ap = argparse.ArgumentParser(description="Thợ Dựng — CapCut Cloud (Google Sheet Cloud — Không dùng Firebase)")
    ap.add_argument("--mode", type=str, default=str(cfg.get("mode") or "sheet_cloud"),
                    choices=["sheet_cloud", "local_simulator"],
                    help="Chế độ chạy: sheet_cloud (mặc định qua Google Sheet Cloud) hoặc local_simulator")
    ap.add_argument("--cloud-port", type=int, default=int(cfg.get("cloud_port") or 18980),
                    help="Cổng Web UI + Cloud API cục bộ cho bản User (18980)")
    ap.add_argument("--admin-port", type=int, default=int(cfg.get("admin_cloud_port") or 18990),
                    help="Cổng độc lập dành riêng cho QuanTriAdmin.exe (18990 — không xung đột với bản User 18980)")
    ap.add_argument("--bridge-port", type=int, default=int(cfg.get("bridge_port") or 18936),
                    help="Cổng Local Bridge trên máy trạm (18936)")
    ap.add_argument("--no-browser", action="store_true", help="Chỉ khởi động server mà không tự mở cửa sổ ứng dụng")
    ap.add_argument("--open-admin", action="store_true", help="Khởi động trên cổng Admin riêng (18990) và mở thẳng trang Quản trị Admin Realtime")
    ap.add_argument("--auto-shutdown", action=argparse.BooleanOptionalAction, default=True,
                    help="Tự động đóng tiến trình ngầm khi người dùng tắt cửa sổ ứng dụng")
    args = ap.parse_args()

    admin_blocked = bool(cfg.get("disable_admin")) or not (PUBLIC_DIR / "admin.html").is_file()

    # Chế độ Quản trị Admin (`QuanTriAdmin.exe` / `--open-admin`):
    # Chạy hoàn toàn độc lập trên cổng riêng `18990` (KHÔNG dùng chung `18980` và KHÔNG đụng tới `18936` của bản User),
    # đảm bảo dù máy đang mở song song bản Người dùng (`disable_admin: True` trên 18980) thì Trang Admin vẫn hoạt động 100%!
    if args.open_admin:
        if admin_blocked:
            _show_fatal_error_box(
                "Tệp này đang nằm trong thư mục bản phân phối Người dùng (đã khoá Admin).\n"
                "Vui lòng chạy QuanTriAdmin.exe trong thư mục quản trị!"
            )
            return

        target_admin_port = int(args.admin_port or 18990)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{target_admin_port}/api/cloud/health", timeout=0.9) as r_chk:
                if r_chk.status == 200:
                    h_data = json.loads(r_chk.read().decode("utf-8", errors="replace"))
                    if isinstance(h_data, dict) and h_data.get("adminEnabled") is True:
                        import webbrowser
                        webbrowser.open(f"http://127.0.0.1:{target_admin_port}/admin.html")
                        return
        except Exception:
            pass

        _release_existing_ports([target_admin_port], bridge_port=-1)
        actual_admin_port = _find_free_port(target_admin_port, avoid_port=args.bridge_port)
        admin_srv = _ReusableThreadingHTTPServer(("127.0.0.1", actual_admin_port), SimulatedFirebaseHostingHandler)
        threading.Thread(target=admin_srv.serve_forever, daemon=True).start()
        td_mod.LAST_PING_TIME = time.time()
        admin_url = f"http://127.0.0.1:{actual_admin_port}/admin.html"
        print("=" * 88, flush=True)
        print(f"  THỢ DỰNG — QUẢN TRỊ ADMIN REALTIME (GOOGLE SHEET CLOUD — CỔNG: {actual_admin_port})", flush=True)
        print(f"  URL Quản trị : {admin_url}", flush=True)
        print("=" * 88, flush=True)
        if not args.no_browser:
            try:
                import webbrowser
                webbrowser.open(admin_url)
            except Exception:
                _open_cloud_app_window(admin_url, actual_admin_port)

        try:
            while True:
                time.sleep(5.0)
                idle_admin_sec = time.time() - float(getattr(td_mod, "LAST_PING_TIME", 0.0) or 0.0)
                if args.auto_shutdown and idle_admin_sec > 21600.0:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            admin_srv.server_close()
        return

    ports_to_clean = [args.bridge_port, args.cloud_port]
    _release_existing_ports(ports_to_clean, bridge_port=args.bridge_port)

    # Dọn dẹp thư mục `.auto_edit_staged` tạm trên các CapCut Drafts chưa khóa
    try:
        for d_info in td_mod.list_capcut_drafts():
            d_path = Path(d_info["draft_dir"])
            shutil.rmtree(d_path / ".auto_edit_staged", ignore_errors=True)
    except Exception:
        pass

    actual_bridge_port = _find_free_port(args.bridge_port)
    ACTIVE_BRIDGE_PORT = actual_bridge_port

    actual_cloud_port = _find_free_port(args.cloud_port, avoid_port=actual_bridge_port)
    hosting_url = f"http://127.0.0.1:{actual_cloud_port}/"
    cloud_api_url = f"http://127.0.0.1:{actual_cloud_port}/api/cloud"
    cloud_srv: Optional[ThreadingHTTPServer] = _ReusableThreadingHTTPServer(
        ("127.0.0.1", actual_cloud_port),
        SimulatedFirebaseHostingHandler,
    )
    threading.Thread(target=cloud_srv.serve_forever, daemon=True).start()

    bridge_srv = start_bridge_server(port=actual_bridge_port, cloud_api_url=cloud_api_url)
    threading.Thread(target=bridge_srv.serve_forever, daemon=True).start()

    td_mod.LAST_PING_TIME = time.time()
    print("=" * 88, flush=True)
    print("  THỢ DỰNG — CAPCUT CLOUD EDITION (GOOGLE SHEET CLOUD — KHÔNG DÙNG FIREBASE)", flush=True)
    print("=" * 88, flush=True)
    print(f"  [1] Giao diện Web App                  : {hosting_url}", flush=True)
    print(f"  [2] License & Solver API               : {cloud_api_url}", flush=True)
    print(f"  [3] Local Bridge (CapCut Draft & GPU)  : http://127.0.0.1:{actual_bridge_port}", flush=True)
    print("=" * 88, flush=True)

    proc: Optional[subprocess.Popen] = None
    if not args.no_browser:
        _close_existing_cloud_app_windows(args.cloud_port)
        if actual_cloud_port != args.cloud_port:
            _close_existing_cloud_app_windows(actual_cloud_port)
        proc = _open_cloud_app_window(hosting_url, actual_cloud_port)

    def _watchdog() -> None:
        time.sleep(35.0)
        while True:
            time.sleep(5.0)
            with td_mod.JOB_LOCK:
                is_busy = bool(td_mod.JOB_STATE.get("running"))
            if is_busy:
                continue
            proc_exited = (proc is None) or (proc.poll() is not None)
            idle_sec = time.time() - float(getattr(td_mod, "LAST_PING_TIME", 0.0) or 0.0)
            if proc_exited and idle_sec > 30.0:
                os._exit(0)

    if args.auto_shutdown and not args.no_browser:
        threading.Thread(target=_watchdog, daemon=True).start()

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        if cloud_srv is not None:
            cloud_srv.server_close()
        bridge_srv.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception as _fatal_exc:
        _err_tb = traceback.format_exc()
        print(_err_tb, flush=True)
        _show_fatal_error_box(
            f"Lỗi khởi chạy Thợ Dựng — CapCut Cloud:\n{_fatal_exc}\n\nChi tiết nhật ký tại:\n{LOG_FILE_PATH}"
        )
        sys.exit(1)
