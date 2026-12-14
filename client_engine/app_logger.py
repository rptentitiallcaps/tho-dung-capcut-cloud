#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app_logger.py — Hệ thống Tự lưu Log Xoay vòng & Truy hồi Lỗi (Crash Dump) cho Thợ Dựng
=======================================================================================
- Ghi tự động mọi `print(...)`, cảnh báo, traceback và tiến trình job vào `<app_root>/logs/thodung_runtime.log`.
- Xoay vòng cứng: tối đa 2 MB / file, giữ 5 bản gần nhất (trần cứng 10 MB, không bao giờ đầy ổ).
- Bắt mọi ngoại lệ chưa xử lý (`sys.excepthook` & `threading.excepthook`) -> ghi `logs/crash_YYYYMMDD_HHMMSS.log`.
- Tự động che/ẩn chuỗi nhạy cảm (license key, token, bearer, firebase secret) trước khi ghi đĩa.
- Bọc try/except tuyệt đối: lỗi I/O của logger không bao giờ làm dừng ứng dụng chính.
"""

from __future__ import annotations

import datetime
import io
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import threading
import traceback
from pathlib import Path
from typing import Optional

_INITIALIZED = False
_LOGGER_LOCK = threading.Lock()
_ACTIVE_LOG_DIR: Optional[Path] = None

_SECRET_PATTERNS = [
    (re.compile(r'("?(?:license_key|key|token|idToken|apiKey|firebase_token|secret)"?\s*[:=]\s*"?)([A-Za-z0-9_\-\.]{8,})("?)', re.IGNORECASE), r"\1***REDACTED***\3"),
    (re.compile(r"(Bearer\s+)([A-Za-z0-9_\-\.]{10,})", re.IGNORECASE), r"\1***REDACTED***"),
]


def redact_secrets(text: str) -> str:
    s = str(text or "")
    for rx, rep in _SECRET_PATTERNS:
        s = rx.sub(rep, s)
    return s


class _TeeStream(io.TextIOBase):
    """Nhân bản luồng stdout/stderr vừa ra console vừa ghi vào RotatingFileHandler."""

    def __init__(self, orig_stream, logger: logging.Logger, level: int) -> None:
        self._orig = orig_stream
        self._logger = logger
        self._level = level
        self._buf = ""

    def write(self, s: str) -> int:
        if not s:
            return 0
        try:
            if self._orig is not None:
                self._orig.write(s)
        except Exception:
            pass
        try:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                clean = line.rstrip("\r")
                if clean:
                    self._logger.log(self._level, redact_secrets(clean))
        except Exception:
            pass
        return len(s)

    def flush(self) -> None:
        try:
            if self._orig is not None:
                self._orig.flush()
        except Exception:
            pass
        try:
            if self._buf.strip():
                self._logger.log(self._level, redact_secrets(self._buf.strip()))
                self._buf = ""
        except Exception:
            pass

    @property
    def encoding(self) -> str:
        return getattr(self._orig, "encoding", "utf-8") or "utf-8"

    def isatty(self) -> bool:
        try:
            return bool(self._orig.isatty()) if self._orig is not None else False
        except Exception:
            return False


def get_logs_dir(app_root: Optional[Path] = None) -> Path:
    if _ACTIVE_LOG_DIR is not None:
        return _ACTIVE_LOG_DIR
    base = Path(app_root) if app_root else Path(__file__).resolve().parent
    if base.name == "client_engine":
        base = base.parent
    return base / "logs"


def write_crash_dump(title: str, exc_type, exc_value, exc_tb, app_root: Optional[Path] = None) -> Optional[Path]:
    try:
        log_dir = get_logs_dir(app_root)
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        crash_file = log_dir / f"crash_{ts}.log"
        tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        payload = (
            f"=== THODUNG CRASH DUMP ===\n"
            f"Time   : {datetime.datetime.now().isoformat(timespec='seconds')}\n"
            f"Context: {title}\n"
            f"Python : {sys.version}\n"
            f"---\n"
            f"{redact_secrets(tb_str)}\n"
        )
        crash_file.write_text(payload, encoding="utf-8", errors="replace")
        # Giữ tối đa 15 file crash gần nhất
        crashes = sorted(log_dir.glob("crash_*.log"), key=lambda p: p.stat().st_mtime)
        while len(crashes) > 15:
            old = crashes.pop(0)
            try:
                old.unlink()
            except Exception:
                pass
        return crash_file
    except Exception:
        return None


def init_app_logging(app_root: Path, app_tag: str = "ThoDung", version: str = "") -> Path:
    """Khởi tạo ghi log xoay vòng + bắt crash dump toàn cục (an toàn khi gọi nhiều lần)."""
    global _INITIALIZED, _ACTIVE_LOG_DIR
    base = Path(app_root)
    if base.name == "client_engine":
        base = base.parent
    log_dir = base / "logs"
    with _LOGGER_LOCK:
        _ACTIVE_LOG_DIR = log_dir
        if _INITIALIZED:
            return log_dir
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / "thodung_runtime.log"
            logger = logging.getLogger("thodung.runtime")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            if not logger.handlers:
                handler = RotatingFileHandler(
                    str(log_file),
                    maxBytes=2 * 1024 * 1024,
                    backupCount=5,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
                logger.addHandler(handler)

            logger.info("=" * 70)
            logger.info(f"SESSION START | App={app_tag} | Version={version or 'N/A'} | PID={os.getpid()}")
            logger.info("=" * 70)

            if not isinstance(sys.stdout, _TeeStream):
                sys.stdout = _TeeStream(sys.stdout, logger, logging.INFO)  # type: ignore[assignment]
            if not isinstance(sys.stderr, _TeeStream):
                sys.stderr = _TeeStream(sys.stderr, logger, logging.ERROR)  # type: ignore[assignment]

            orig_excepthook = sys.excepthook

            def _hook(exc_type, exc_value, exc_tb):
                cf = write_crash_dump(f"{app_tag} MainThread", exc_type, exc_value, exc_tb, app_root=base)
                try:
                    logger.error(f"UNHANDLED EXCEPTION (saved: {cf}): {redact_secrets(str(exc_value))}")
                except Exception:
                    pass
                try:
                    orig_excepthook(exc_type, exc_value, exc_tb)
                except Exception:
                    pass

            sys.excepthook = _hook

            if hasattr(threading, "excepthook"):
                orig_th_hook = threading.excepthook

                def _th_hook(args):
                    cf = write_crash_dump(
                        f"{app_tag} Thread:{getattr(args.thread, 'name', '?')}",
                        args.exc_type,
                        args.exc_value,
                        args.exc_traceback,
                        app_root=base,
                    )
                    try:
                        logger.error(f"THREAD EXCEPTION (saved: {cf}): {redact_secrets(str(args.exc_value))}")
                    except Exception:
                        pass
                    try:
                        orig_th_hook(args)
                    except Exception:
                        pass

                threading.excepthook = _th_hook

            _INITIALIZED = True
        except Exception:
            pass
    return log_dir
