#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ota_updater.py — Bộ Tự Động Cập Nhật Siêu Tốc (OTA Hot-Update ~1.5 MB) cho Thợ Dựng Cloud
=========================================================================================
Cơ chế hoạt động:
  1. Đọc phiên bản hiện tại từ `version.json` (VD: `0.1.0`) và đối chiếu với `appUpdate` trên
     Google Sheet Cloud / Firebase Cloud (`latestVersion`, `updateZipUrl`, `updateSha256`, `forceUpdate`).
  2. Tự động nhận diện & chuyển đổi link chia sẻ Google Drive (`drive.google.com/file/d/<ID>/...`)
     sang link tải trực tiếp (`drive.usercontent.google.com/download?id=<ID>&export=download&confirm=t`).
  3. Kiểm tra toàn vẹn mật mã `SHA-256` trước khi giải nén đè lên các phân hệ code
     (`client_engine/`, `local_bridge/`, `public/`, `functions/`, `run_local_firebase_trial.py`, `version.json`),
     GIỮ NGUYÊN 100% bản quyền đã kích hoạt (`.license_local_vault.json`) và cấu hình `cloud_config.json`.
  4. Tự khởi động lại `ThoDungCloud.exe` vào phiên bản mới ngay sau khi giải nén hoàn tất.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Tuple

ALLOWED_UPDATE_PREFIXES = (
    "client_engine/",
    "local_bridge/",
    "public/",
    "functions/",
    "mcp_server/",
)
ALLOWED_UPDATE_ROOT_FILES = {
    "run_local_firebase_trial.py",
    "version.json",
    "HUONG_DAN_SU_DUNG.txt",
}
PROTECTED_FILENAMES = {
    ".license_local_vault.json",
    "cloud_config.json",
    ".local_cloud_state.json",
    "sfx_manifest.json",
    "admin.html",
    "QuanTriAdmin.exe",
}
PROTECTED_PREFIXES = (
    "sfx_library/",
    "logs/",
)


def parse_semver(ver_str: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(ver_str or "0.0.0"))]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:4])


def is_newer_version(latest_ver: str, current_ver: str) -> bool:
    if not latest_ver or not str(latest_ver).strip():
        return False
    return parse_semver(latest_ver) > parse_semver(current_ver)


def read_local_app_version(app_root: Path) -> Dict[str, str]:
    v_path = app_root / "version.json"
    if v_path.is_file():
        try:
            d = json.loads(v_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(d, dict) and d.get("version"):
                return {
                    "version": str(d["version"]).strip(),
                    "release_name": str(d.get("release_name") or f"v{d['version']}"),
                }
        except Exception:
            pass
    return {"version": "0.1.0", "release_name": "OFFICIAL RELEASE V0.1"}


def normalize_download_url(raw_url: str) -> str:
    """Chuyển đổi tự động link chia sẻ Google Drive sang link tải file trực tiếp không bị chặn trang xác nhận."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    m = re.search(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)", url)
    if not m:
        m = re.search(r"drive\.google\.com/open\?id=([a-zA-Z0-9_-]+)", url)
    if m:
        fid = m.group(1)
        return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
    return url


def _make_https_ssl_context():
    import ssl

    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


def _download_bytes_ipv4_preferred(url: str, timeout_sec: float = 65.0) -> bytes:
    import http.client
    import socket

    if url.startswith("file://"):
        with urllib.request.urlopen(url, timeout=timeout_sec) as r_file:
            return r_file.read()

    class _OtaIPv4HTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            infos = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
            infos.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
            last_err = None
            for af, socktype, proto, _c, sa in infos:
                s = None
                try:
                    s = socket.socket(af, socktype, proto)
                    s.settimeout(6.0)
                    s.connect(sa)
                    s.settimeout(float(self.timeout or timeout_sec))
                    self.sock = self._context.wrap_socket(s, server_hostname=self.host)
                    return
                except OSError as err:
                    last_err = err
                    if s is not None:
                        try:
                            s.close()
                        except Exception:
                            pass
            if last_err is not None:
                raise last_err
            raise OSError(f"Không kết nối được tới {self.host}")

    class _OtaIPv4HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_OtaIPv4HTTPSConnection, req, context=self._context)

    ssl_ctx = _make_https_ssl_context()
    last_exc = None
    for attempt in range(2):
        opener = urllib.request.build_opener(_OtaIPv4HTTPSHandler(context=ssl_ctx))
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "ThoDungCapCutCloud-OTA/1.1", "Connection": "close"},
            method="GET",
        )
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(1.0)
    raise RuntimeError(f"Không thể tải gói cập nhật từ máy chủ lưu trữ: {last_exc}") from last_exc


def download_and_apply_ota_zip(
    app_root: Path,
    download_url: str,
    expected_sha256: str = "",
    target_version: str = "",
    restart_after: bool = True,
) -> Dict[str, Any]:
    direct_url = normalize_download_url(download_url)
    if not direct_url.startswith(("http://", "https://", "file://")):
        raise ValueError("Đường dẫn tải gói cập nhật không hợp lệ.")

    tmp_dir = Path(tempfile.mkdtemp(prefix="thodung_ota_"))
    zip_path = tmp_dir / "ota_patch.zip"

    try:
        raw_bytes = _download_bytes_ipv4_preferred(direct_url, timeout_sec=65.0)

        if len(raw_bytes) < 256:
            raise RuntimeError("Gói cập nhật tải về rỗng hoặc bị lỗi đường truyền.")

        actual_sha256 = hashlib.sha256(raw_bytes).hexdigest().lower()
        clean_expected = (expected_sha256 or "").strip().lower()
        if clean_expected and actual_sha256 != clean_expected:
            raise PermissionError(
                f"Mã kiểm tra toàn vẹn SHA-256 không khớp (nhận {actual_sha256[:12]}..., cần {clean_expected[:12]}...)."
            )

        zip_path.write_bytes(raw_bytes)
        if not zipfile.is_zipfile(zip_path):
            raise ValueError("Tệp tải về không phải gói nén .zip hợp lệ (kiểm tra quyền chia sẻ Công khai trên Google Drive).")

        updated_files = 0
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel_posix = info.filename.replace("\\", "/").lstrip("/")
                if ".." in rel_posix.split("/"):
                    continue
                base_name = Path(rel_posix).name
                if base_name in PROTECTED_FILENAMES or any(rel_posix.startswith(pp) for pp in PROTECTED_PREFIXES):
                    continue
                allowed = (
                    rel_posix in ALLOWED_UPDATE_ROOT_FILES
                    or any(rel_posix.startswith(pref) for pref in ALLOWED_UPDATE_PREFIXES)
                )
                if not allowed:
                    continue
                dst_file = (app_root / rel_posix).resolve()
                if not str(dst_file).startswith(str(app_root.resolve())):
                    continue
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                dst_file.write_bytes(zf.read(info))
                updated_files += 1

        if updated_files == 0:
            raise RuntimeError("Gói .zip không chứa tệp cập nhật hợp lệ nào của Thợ Dựng.")

        if target_version:
            v_file = app_root / "version.json"
            v_obj = read_local_app_version(app_root)
            v_obj["version"] = target_version.strip()
            v_obj["release_name"] = f"OFFICIAL RELEASE V{target_version.strip()}"
            v_file.write_text(json.dumps(v_obj, indent=2, ensure_ascii=False), encoding="utf-8")

        if restart_after:
            def _delayed_restart() -> None:
                time.sleep(0.9)
                # Đóng sạch cửa sổ giao diện phiên bản cũ trước khi khởi chạy bản mới (tránh tồn tại 2 window)
                if os.name == "nt":
                    try:
                        import ctypes
                        from ctypes import wintypes as wt

                        u32 = ctypes.windll.user32
                        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
                        old_hwnds = []

                        def _cb_old(hwnd, lparam):
                            if not u32.IsWindowVisible(hwnd):
                                return True
                            ln = u32.GetWindowTextLengthW(hwnd)
                            if ln <= 0:
                                return True
                            b = ctypes.create_unicode_buffer(ln + 1)
                            u32.GetWindowTextW(hwnd, b, ln + 1)
                            tl = (b.value or "").strip().lower()
                            if "quản trị" in tl or "quan tri" in tl or "admin" in tl:
                                return True
                            if ("thợ dựng" in tl and "capcut" in tl) or ("tho dung" in tl and "capcut" in tl) or "127.0.0.1:18980" in tl:
                                cb = ctypes.create_unicode_buffer(128)
                                u32.GetClassNameW(hwnd, cb, 128)
                                if "chrome_widgetwin" in (cb.value or "").lower():
                                    old_hwnds.append(int(hwnd))
                            return True

                        u32.EnumWindows(WNDENUMPROC(_cb_old), 0)
                        for h in old_hwnds:
                            u32.PostMessageW(h, 0x0010, 0, 0)
                        if old_hwnds:
                            time.sleep(0.35)
                    except Exception:
                        pass
                exe_cand = app_root / "ThoDungCloud.exe"
                no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
                try:
                    if exe_cand.is_file():
                        subprocess.Popen([str(exe_cand)], cwd=str(app_root), creationflags=no_win)
                    else:
                        subprocess.Popen([sys.executable, str(app_root / "run_local_firebase_trial.py")], cwd=str(app_root), creationflags=no_win)
                except Exception:
                    pass
                os._exit(0)

            threading.Thread(target=_delayed_restart, daemon=True).start()

        return {
            "ok": True,
            "updatedFiles": updated_files,
            "sha256": actual_sha256,
            "newVersion": read_local_app_version(app_root)["version"],
            "restarting": restart_after,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
