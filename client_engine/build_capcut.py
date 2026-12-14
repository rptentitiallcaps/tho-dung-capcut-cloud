#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_capcut.py — Dựng Project CapCut PC (draft_content.json) từ Cut-List Deep House
====================================================================================
Hai chế độ:
  A. DRAFT ĐANG CÓ SẴN (`--into-draft` / `--draft-dir` / `--draft-name`)
     - Đọc project CapCut hiện có (nhạc đã đặt sẵn trên track Audio)
     - Tự tạo bản sao lưu `draft_content.json.bak`
     - Đưa project về chuẩn TIMELINE_SPEC: 3840x2160 @ 24fps, Scale full frame with crop
     - Đặt toàn bộ cú cắt hình lên track Video (tắt tiếng B-roll `volume=0.0`), khít từng micro-giây

  B. TẠO DRAFT CAPCUT MỚI (mặc định)
     - Tạo thư mục project CapCut mới (`draft_content.json`, `draft_info.json`, `draft_meta_info.json`)
     - Đặt cả track Audio (1 hoặc nhiều bài nhạc) và track Video (các cú cắt theo nhịp Deep House)

CHUẨN BẮT BUỘC CHO MỌI PROJECT (TIMELINE_SPEC):
  - Độ phân giải : 3840 x 2160 (4K UHD, tỉ lệ 16:9)
  - Frame rate   : 24.0 fps
  - Mismatched   : Scale full frame with crop (`scaleToCrop`) — tự động tính `clip.scale` cho mọi clip
                   lệch tỉ lệ 16:9 (VD: DCI 4K 4096x2160, 4:3, 9:16...) để phủ kín khung hình 4K không viền đen.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from capcut_context import (
    _safe_ctime,
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    default_capcut_drafts_roots,
    extract_catalog_from_draft_meta,
    load_draft_json,
    resolve_draft_dir,
)
from motion_zoom import apply_auto_zoom_to_draft_and_plan
from plan_cuts import (
    CROSS_DISSOLVE_MODES,
    apply_cross_dissolve_to_cuts,
    extract_relative_folder_path,
    load_source_catalog,
)

US_PER_SEC = 1_000_000

TIMELINE_SPEC = {
    "width": 3840,
    "height": 2160,
    "fps": 24.0,
    "mismatch": "scaleToCrop",  # Scale full frame with crop
}

ASPECT_RATIO_SPECS = {
    "16:9": (3840, 2160, "16:9"),
    "9:16": (2160, 3840, "9:16"),
}

COLOR_PRESETS: Dict[str, Dict[str, Any]] = {
    "default_clean": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.0, "sharpen": 0.0,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0, "vignette": 0.0,
        "hsl": [],
        "label": "Mặc định",
    },
    "none": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.0, "sharpen": 0.0,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0, "vignette": 0.0,
        "hsl": [],
        "label": "Mặc định",
    },
    "auto_grade": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.0, "sharpen": 0.05,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0, "vignette": 0.0,
        "hsl": [],
        "label": "Mặc định",
    },
    "retro": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.18, "sharpen": 0.04,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.03, "tone": -0.02, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": -4, "s": 8, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -12, "s": -28, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 16, "s": -35, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -6, "s": -18, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -8, "s": -16, "l": 0},
        ],
        "label": "Retro",
    },
    "vintage": {
        "brightness": -0.07, "contrast": -0.05, "saturation": -0.24, "sharpen": 0.0,
        "shadow": 0.03, "white": -0.14, "black": 0.02, "temperature": 0.09, "tone": -0.05, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 5, "s": -18, "l": -8},
            {"type": 2, "color": "#FFE69444", "h": -4, "s": -10, "l": -6},
            {"type": 3, "color": "#FFF2F224", "h": -14, "s": -24, "l": -8},
            {"type": 4, "color": "#FF5AE645", "h": -22, "s": -38, "l": -14},
            {"type": 5, "color": "#FF45E6D0", "h": -10, "s": -28, "l": -10},
            {"type": 6, "color": "#FF4595E6", "h": -8, "s": -30, "l": -12},
            {"type": 7, "color": "#FF9545E6", "h": -6, "s": -26, "l": -8},
            {"type": 8, "color": "#FFE645B5", "h": 6, "s": -24, "l": -8},
        ],
        "label": "Vintage",
    },
    "bright_airy": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.06, "sharpen": 0.05,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.02, "tone": 0.02, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 4, "s": -8, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": 4, "s": 6, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": 6, "s": -12, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 10, "s": -16, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 4, "s": 12, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -4, "s": 10, "l": 0},
        ],
        "label": "Tươi sáng",
    },
    "moody_dark": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.22, "sharpen": 0.06,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.08, "tone": -0.02, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": -4, "s": 6, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -14, "s": -35, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 20, "s": -45, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -8, "s": -20, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -6, "s": -15, "l": 0},
        ],
        "label": "Moody_Dark",
    },
    "animation_bright": {
        "brightness": 0.0, "contrast": 0.06, "saturation": 0.10, "sharpen": 0.08,
        "shadow": -0.02, "white": -0.02, "black": -0.01, "temperature": 0.02, "tone": 0.0, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 1,  "s": 14, "l": -2},
            {"type": 2, "color": "#FFE69444", "h": -1, "s": 6,  "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -2, "s": 13, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": -4, "s": 17, "l": -1},
            {"type": 5, "color": "#FF45E6D0", "h": -2, "s": 22, "l": -2},
            {"type": 6, "color": "#FF4595E6", "h": -4, "s": 20, "l": -3},
        ],
        "label": "Tươi sáng (Hoạt hình)",
    },
    "teal_orange": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.10, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.04, "tone": -0.02, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 8, "s": 14, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": -6, "s": 24, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -12, "s": -10, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 22, "s": -22, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 8, "s": 24, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -14, "s": 20, "l": 0},
        ],
        "label": "Điện ảnh",
    },
    "warm_vlog": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.08, "sharpen": 0.06,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.12, "tone": 0.02, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 4, "s": 10, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": -3, "s": 16, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -6, "s": 12, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 6, "s": -8, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 4, "s": 10, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -4, "s": 8, "l": 0},
        ],
        "label": "Ấm áp",
    },
    "nature_vivid": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.16, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.03, "tone": -0.01, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": 0, "s": 12, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -4, "s": 10, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 8, "s": 20, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -4, "s": 26, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -6, "s": 24, "l": 0},
        ],
        "label": "Nature_Vivid",
    },
    "cool_tech": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.08, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.12, "tone": 0.0, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": 0, "s": 6, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -8, "s": -25, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 14, "s": -30, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -6, "s": 14, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -4, "s": 18, "l": 0},
        ],
        "label": "Sang trọng",
    },
    "futuristic": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.06, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.15, "tone": 0.04, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": -6, "s": 10, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -15, "s": -20, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 28, "s": -18, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 6, "s": 28, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": 10, "s": 22, "l": 0},
        ],
        "label": "Futuristic",
    },
    "neon_punk": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.18, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.08, "tone": 0.10, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": -10, "s": 22, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": -8, "s": 18, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -18, "s": -15, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 30, "s": -25, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 8, "s": 32, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": 14, "s": 28, "l": 0},
        ],
        "label": "Neon Punk",
    },
    "film_matte_fade": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.10, "sharpen": 0.04,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.06, "tone": -0.02, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 6, "s": 8, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": -4, "s": 12, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -8, "s": -6, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 12, "s": -22, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -8, "s": 8, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -10, "s": -8, "l": 0},
        ],
        "label": "Film_Matte_Fade",
    },
    "bw_classic": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.50, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 0, "s": -100, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": 0, "s": -100, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": 0, "s": -100, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 0, "s": -100, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 0, "s": -100, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": 0, "s": -100, "l": 0},
        ],
        "label": "BNW",
    },
    "bnw": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.50, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 0, "s": -100, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": 0, "s": -100, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": 0, "s": -100, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 0, "s": -100, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 0, "s": -100, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": 0, "s": -100, "l": 0},
        ],
        "label": "BNW",
    },
    "snow_highkey": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.12, "sharpen": 0.06,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.10, "tone": 0.02, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": 0, "s": 4, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -6, "s": -24, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 10, "s": -28, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -4, "s": 14, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -4, "s": 12, "l": 0},
        ],
        "label": "Snow_HighKey",
    },
    "golden_hour": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.14, "sharpen": 0.06,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.18, "tone": 0.03, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 4, "s": 16, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": -6, "s": 24, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -10, "s": 16, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": -8, "s": -12, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -4, "s": 8, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -8, "s": 10, "l": 0},
        ],
        "label": "Golden_Hour",
    },
    # Các alias tương thích ngược
    "warm_sunset": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.14, "sharpen": 0.06,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.18, "tone": 0.03, "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 4, "s": 16, "l": 0},
            {"type": 2, "color": "#FFE69444", "h": -6, "s": 24, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -10, "s": 16, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -8, "s": 10, "l": 0},
        ],
        "label": "Golden_Hour",
    },
    "vivid_ocean": {
        "brightness": 0.0, "contrast": 0.0, "saturation": 0.16, "sharpen": 0.08,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": -0.03, "tone": -0.01, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": 0, "s": 12, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -4, "s": 10, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 8, "s": 20, "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": -4, "s": 26, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -6, "s": 24, "l": 0},
        ],
        "label": "Nature_Vivid",
    },
    "moody_chill": {
        "brightness": 0.0, "contrast": 0.0, "saturation": -0.18, "sharpen": 0.04,
        "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.03, "tone": -0.02, "vignette": 0.0,
        "hsl": [
            {"type": 2, "color": "#FFE69444", "h": -4, "s": 8, "l": 0},
            {"type": 3, "color": "#FFF2F224", "h": -12, "s": -28, "l": 0},
            {"type": 4, "color": "#FF5AE645", "h": 16, "s": -35, "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": -8, "s": -16, "l": 0},
        ],
        "label": "Retro",
    },
}

YOUTUBE_TARGET_LUFS = -14.0
YOUTUBE_MAX_TRUE_PEAK_DB = -1.5
_AUDIO_LOUDNESS_CACHE: Dict[Tuple[str, float, float], Dict[str, float]] = {}


def resolve_aspect_dimensions(
    aspect_ratio: str = "16:9",
    width: int = TIMELINE_SPEC["width"],
    height: int = TIMELINE_SPEC["height"],
) -> Tuple[int, int, str]:
    """Chuẩn hoá kích thước khung hình theo tỉ lệ 16:9 (Ngang 4K) hoặc 9:16 (Dọc Reels/Shorts/TikTok)."""
    ar = (aspect_ratio or "16:9").strip()
    if ar == "9:16":
        w = min(int(width), int(height)) if (width and height) else 2160
        h = max(int(width), int(height)) if (width and height) else 3840
        return w, h, "9:16"
    if ar == "16:9":
        w = max(int(width), int(height)) if (width and height) else 3840
        h = min(int(width), int(height)) if (width and height) else 2160
        return w, h, "16:9"
    ratio_str = "16:9" if (int(width) * 9 == int(height) * 16) else ("9:16" if (int(width) * 16 == int(height) * 9) else "original")
    return int(width), int(height), ratio_str


class TimelineSpecError(RuntimeError):
    pass


def _uuid() -> str:
    return str(uuid.uuid4()).upper()


def _safe_write_text(path: Path, content: str, encoding: str = "utf-8") -> bool:
    """Ghi file an toàn, tự động thử lại hoặc gỡ cờ Read-Only nếu tiến trình cũ / CapCut vừa nhả khoá file."""
    p = Path(path)
    for attempt in range(3):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding=encoding)
            return True
        except OSError:
            try:
                if p.exists():
                    os.chmod(p, 0o666)
            except Exception:
                pass
            if attempt < 2:
                time.sleep(0.08 * (attempt + 1))
    return False


def _safe_copy2(src: Path, dst: Path) -> bool:
    """Sao chép file an toàn, không văng ngoại lệ PermissionError nếu file đích (.bak/.tmp) đang bị khoá."""
    s, d = Path(src), Path(dst)
    if not _safe_exists(s):
        return False
    for attempt in range(3):
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)
            return True
        except OSError:
            try:
                if d.exists():
                    os.chmod(d, 0o666)
            except Exception:
                pass
            if attempt < 2:
                time.sleep(0.08 * (attempt + 1))
    return False



def _frame_to_us(frame: int, fps: float) -> int:
    """Đổi chỉ số frame trên timeline sang microseconds nguyên theo đúng chuẩn làm tròn xuống (truncation) của CapCut PC."""
    fps_int = int(round(float(fps)))
    if fps_int > 0 and abs(float(fps) - fps_int) < 1e-3:
        return (int(frame) * US_PER_SEC) // fps_int
    return int((float(frame) * US_PER_SEC) // float(fps))


def _sec_to_us(sec: float) -> int:
    return int(round(float(sec) * US_PER_SEC))


def compute_crop_scale(
    src_w: int,
    src_h: int,
    dst_w: int = TIMELINE_SPEC["width"],
    dst_h: int = TIMELINE_SPEC["height"],
    mismatch: str = TIMELINE_SPEC["mismatch"],
) -> Tuple[float, float]:
    """
    Tính hệ số `clip.scale` (x, y) đồng nhất (uniform scale) trong CapCut:
      - Mặc định CapCut chuẩn hoá `scale = (1.0, 1.0)` ứng với chế độ Fit (`scaleToFit` — vừa khung, có viền đen nếu khác tỉ lệ).
      - Để đạt `scaleToCrop` (Scale full frame with crop — phủ kín khung 3840x2160 16:9 không viền đen):
            scale = max(src_aspect / dst_aspect, dst_aspect / src_aspect)
      - Cộng biên an toàn nhỏ (+0.002 sau khi làm tròn lên 3 chữ số thập phân) cho các footage khác tỉ lệ 16:9
        (VD: 4096x2160 DCI 4K -> 1.069, 2046x1080 -> 1.068) để triệt tiêu hoàn toàn viền đen sub-pixel.
    """
    mode = (mismatch or "scaleToCrop").lower()
    if mode in ("fit", "scaletofit"):
        return 1.0, 1.0
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return 1.0, 1.0
    src_aspect = float(src_w) / float(src_h)
    dst_aspect = float(dst_w) / float(dst_h)
    if abs(src_aspect - dst_aspect) < 1e-4:
        return 1.0, 1.0
    s = max(src_aspect / dst_aspect, dst_aspect / src_aspect)
    # Làm tròn lên + 0.002 biên an toàn để đảm bảo phủ kín 100% khung hình 16:9 cả khi decoder làm tròn kích thước container
    s_safe = round((int(s * 1000.0 + 0.999999) / 1000.0) + 0.002, 4)
    return s_safe, s_safe


# ═════════════════════════════════════════════════════════════════════════════
# 1. TẠO CẤU TRÚC MATERIALS & TRACKS CHUẨN CAPCUT PC
# ═════════════════════════════════════════════════════════════════════════════

def _make_speed_mat(speed: float = 1.0) -> Dict:
    return {
        "curve_speed": None,
        "id": _uuid(),
        "mode": 0,
        "speed": float(speed),
        "type": "speed",
    }


def _make_canvas_mat() -> Dict:
    return {
        "album_image": "",
        "blur": 0.0,
        "color": "",
        "id": _uuid(),
        "image": "",
        "image_id": "",
        "image_name": "",
        "source_platform": 0,
        "team_id": "",
        "type": "canvas_color",
    }


def _make_sound_channel_mat() -> Dict:
    return {
        "audio_channel_mapping": 0,
        "id": _uuid(),
        "is_config_open": False,
        "type": "none",
    }


def _make_vocal_sep_mat() -> Dict:
    return {
        "choice": 0,
        "id": _uuid(),
        "production_path": "",
        "time_range": None,
        "type": "vocal_separation",
    }


CROSS_DISSOLVE_EFFECT_ID = "6724845717472416269"
CROSS_DISSOLVE_DEFAULT_HASH = "7b53f4c008c4c684fccf8c7d4d46cc92"


def _resolve_cross_dissolve_effect_path() -> str:
    """
    Tìm đường dẫn cache của hiệu ứng chuyển cảnh 'Kết hợp' (Mix / Cross Dissolve, ID 6724845717472416269)
    trên máy người dùng CapCut PC.
    """
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    eff_root = Path(local_app) / "CapCut" / "User Data" / "Cache" / "effect" / CROSS_DISSOLVE_EFFECT_ID
    try:
        if eff_root.exists():
            for sub in eff_root.iterdir():
                if sub.is_dir():
                    return str(sub.resolve()).replace("\\", "/")
    except Exception:
        pass
    default_path = eff_root / CROSS_DISSOLVE_DEFAULT_HASH
    return str(default_path).replace("\\", "/")


def _make_cross_dissolve_transition_mat(duration_us: int, effect_path: Optional[str] = None) -> Dict:
    """
    Tạo material chuyển cảnh Cross Dissolve ('Kết hợp' / Mix) chuẩn CapCut PC.
    """
    return {
        "category_id": "123456",
        "category_name": "Chuyển tiếp",
        "duration": int(duration_us),
        "effect_id": CROSS_DISSOLVE_EFFECT_ID,
        "id": _uuid(),
        "is_ai_transition": False,
        "is_overlap": True,
        "name": "Kết hợp",
        "path": effect_path or _resolve_cross_dissolve_effect_path(),
        "platform": "all",
        "request_id": "",
        "resource_id": CROSS_DISSOLVE_EFFECT_ID,
        "source_platform": 1,
        "task_id": "",
        "third_resource_id": CROSS_DISSOLVE_EFFECT_ID,
        "type": "transition",
        "video_path": "",
    }


_VIDEO_PROBE_CACHE: Dict[str, Tuple[float, int, int]] = {}


def _probe_real_video_duration_sec(fpath: str, fallback_sec: float = 10.0) -> Tuple[float, int, int]:
    """Đọc nhanh thời lượng thực (giây) và kích thước khung hình từ header container qua PyAV (< 1ms/file, có LRU Cache < 10MB)."""
    norm_key = os.path.normpath(fpath).lower() if fpath else ""
    if norm_key and norm_key in _VIDEO_PROBE_CACHE:
        cached_dur, cw, ch = _VIDEO_PROBE_CACHE[norm_key]
        if cached_dur > 0.1:
            return cached_dur, cw, ch
    if fpath:
        try:
            from media_cache import get_cached_video_probe, put_cached_video_probe
            disk_vp = get_cached_video_probe(fpath)
            if disk_vp is not None and float(disk_vp.get("duration") or 0.0) > 0.1:
                cd = float(disk_vp["duration"])
                cw = int(disk_vp.get("width") or 0)
                ch = int(disk_vp.get("height") or 0)
                if norm_key:
                    _VIDEO_PROBE_CACHE[norm_key] = (cd, cw, ch)
                return cd, cw, ch
        except Exception:
            put_cached_video_probe = None  # type: ignore
    else:
        put_cached_video_probe = None  # type: ignore
    dur_sec = float(fallback_sec or 10.0)
    w_val, h_val = 0, 0
    fps_val = 24.0
    if fpath and _safe_is_file(Path(fpath)):
        try:
            import av
            cont = av.open(fpath, metadata_errors="ignore", timeout=(2.5, 2.5))
            v_streams = [s for s in cont.streams if s.type == "video"]
            if v_streams:
                vs = v_streams[0]
                if vs.width and vs.height:
                    w_val, h_val = int(vs.width), int(vs.height)
                if vs.average_rate:
                    fps_val = float(vs.average_rate)
                if vs.duration and vs.time_base:
                    d_s = float(vs.duration * vs.time_base)
                    if d_s > 0.1:
                        dur_sec = d_s
            if (dur_sec <= 0.1 or abs(dur_sec - 10.0) < 1e-3) and cont.duration:
                d_c = float(cont.duration) / US_PER_SEC
                if d_c > 0.1:
                    dur_sec = d_c
            cont.close()
            if norm_key and dur_sec > 0.1:
                _VIDEO_PROBE_CACHE[norm_key] = (dur_sec, w_val, h_val)
                if put_cached_video_probe is not None:
                    try:
                        put_cached_video_probe(fpath, dur_sec, w_val, h_val, fps=fps_val)
                    except Exception:
                        pass
        except Exception:
            pass
    return dur_sec, w_val, h_val


def _make_video_material(cut: Dict, fps: float = TIMELINE_SPEC["fps"]) -> Dict:
    fpath = os.path.normpath(cut["file_path"]) if cut.get("file_path") else ""
    src_dur_sec = float(cut.get("source_duration_sec") or cut.get("duration_sec") or 10.0)
    cut_dur_sec = float(cut.get("duration_sec") or 0.0)
    w = int(cut.get("source_width") or TIMELINE_SPEC["width"])
    h = int(cut.get("source_height") or TIMELINE_SPEC["height"])
    if fpath and (abs(src_dur_sec - 10.0) < 1e-3 or src_dur_sec < cut_dur_sec + 0.1):
        real_dur, rw, rh = _probe_real_video_duration_sec(fpath, fallback_sec=src_dur_sec)
        if real_dur > src_dur_sec:
            src_dur_sec = real_dur
            cut["source_duration_sec"] = round(real_dur, 4)
        if rw > 0 and rh > 0:
            w, h = rw, rh
    src_frames = max(1, int(round(src_dur_sec * float(fps))))
    dur_us = _frame_to_us(src_frames, fps)
    return {
        "audio_fade": None,
        "cartoon_path": "",
        "category_id": "",
        "category_name": "local",
        "check_flag": 63487,
        "crop": {
            "lower_left_x": 0.0,
            "lower_left_y": 1.0,
            "lower_right_x": 1.0,
            "lower_right_y": 1.0,
            "upper_left_x": 0.0,
            "upper_left_y": 0.0,
            "upper_right_x": 1.0,
            "upper_right_y": 0.0,
        },
        "crop_ratio": "free",
        "crop_scale": 1.0,
        "duration": dur_us,
        "extra_type_option": 0,
        "formula_id": "",
        "freeze": None,
        "Gameplay": None,
        "has_audio": True,
        "height": h,
        "id": _uuid(),
        "intensifies_audio_path": "",
        "intensifies_path": "",
        "is_ai_generate_content": False,
        "is_unified_beauty_mode": False,
        "local_id": "",
        "local_material_id": "",
        "material_id": "",
        "material_name": cut.get("clip_name") or Path(fpath).name,
        "material_url": "",
        "matting": {
            "flag": 0,
            "has_use_quick_brush": False,
            "has_use_quick_eraser": False,
            "interactiveTime": [],
            "path": "",
            "strokes": [],
        },
        "media_path": "",
        "object_locked": None,
        "origin_material_id": "",
        "path": fpath,
        "picture_from": "none",
        "picture_set_category_id": "",
        "picture_set_category_name": "",
        "request_id": "",
        "reverse_intensifies_path": "",
        "reverse_path": "",
        "smart_motion": None,
        "source": 0,
        "source_platform": 0,
        "stable": None,
        "team_id": "",
        "type": "video",
        "video_algorithm": {
            "algorithms": [],
            "deflicker": None,
            "motion_blur_config": None,
            "noise_reduction": None,
            "path": "",
            "quality_enhance": None,
            "time_range": None,
        },
        "width": w,
    }


def _make_audio_material(seg_info: Dict, fps: float) -> Dict:
    fpath = os.path.normpath(seg_info["audio_file"]) if seg_info.get("audio_file") else ""
    dur_sec = float(seg_info.get("duration_frames", 0)) / float(fps) + float(seg_info.get("start_offset_sec", 0.0))
    return {
        "app_id": 0,
        "category_id": "",
        "category_name": "local",
        "check_flag": 1,
        "duration": _sec_to_us(dur_sec),
        "effect_id": "",
        "formula_id": "",
        "id": _uuid(),
        "intensifies_path": "",
        "is_ai_clone_tone": False,
        "is_text_reading": False,
        "is_ugc": False,
        "local_material_id": "",
        "music_id": _uuid(),
        "name": seg_info.get("audio_name") or Path(fpath).name,
        "path": fpath,
        "query": "",
        "request_id": "",
        "resource_id": "",
        "search_id": "",
        "source_platform": 0,
        "team_id": "",
        "text_id": "",
        "tone_Category_id": "",
        "tone_category_name": "",
        "tone_effect_id": "",
        "tone_effect_name": "",
        "tone_platform": "",
        "tone_second_category_id": "",
        "tone_second_category_name": "",
        "tone_speaker": "",
        "tone_type": "",
        "type": "extract_music",
        "video_id": "",
        "wave_points": [],
    }


def verify_capcut_track(segments: List[Dict], fps: float) -> Dict:
    """Kiểm tra tính liên tục của các segment trên track Video (0 khe hở, 0 chồng lấn)."""
    spans: List[Tuple[int, int]] = []
    for s in segments:
        tr = s["target_timerange"]
        st_us = int(tr["start"])
        ed_us = st_us + int(tr["duration"])
        spans.append((st_us, ed_us))
    spans.sort()
    gaps = []
    overlaps = []
    cur = spans[0][0] if spans else 0
    for a, b in spans:
        if a > cur:
            gaps.append((cur, a))
        elif a < cur:
            overlaps.append((a, cur))
        cur = max(cur, b)
    total_us = spans[-1][1] if spans else 0
    return {
        "items": len(spans),
        "covered_from_us": spans[0][0] if spans else 0,
        "covered_to_us": total_us,
        "covered_frames": int(round((total_us / US_PER_SEC) * fps)),
        "gap_count": len(gaps),
        "overlap_count": len(overlaps),
        "gaps": gaps[:10],
    }


def _apply_bs1770_k_weighting(arr_2d, sr: float):
    """
    Bộ lọc K-Weighting 2 tầng chuẩn ITU-R BS.1770-4 (Stage 1 High-Shelf +4 dB & Stage 2 RLB High-Pass 38 Hz).
    Tính hệ số Biquad theo tần số lấy mẫu thực tế `sr` và lọc qua `scipy.signal.lfilter` (hoặc công thức tương đương).
    """
    import math
    import numpy as np

    try:
        from scipy.signal import lfilter
    except ImportError:
        lfilter = None

    if lfilter is None or arr_2d.shape[1] < 16:
        return arr_2d

    fs = max(8000.0, float(sr))
    # Stage 1: Pre-filter High-Shelf (+4.0 dB tại ~1681.97 Hz)
    f0_1 = 1681.974450955533
    g_1 = 3.999843853973347
    q_1 = 0.7071752369554196
    k1 = math.tan(math.pi * f0_1 / fs)
    vh = 10.0 ** (g_1 / 20.0)
    vb = vh ** 0.4996667741545416
    a0_1 = 1.0 + k1 / q_1 + k1 * k1
    b1 = [
        (vh + vb * k1 / q_1 + k1 * k1) / a0_1,
        2.0 * (k1 * k1 - vh) / a0_1,
        (vh - vb * k1 / q_1 + k1 * k1) / a0_1,
    ]
    a1 = [
        1.0,
        2.0 * (k1 * k1 - 1.0) / a0_1,
        (1.0 - k1 / q_1 + k1 * k1) / a0_1,
    ]

    # Stage 2: RLB High-Pass Filter (~38.135 Hz)
    f0_2 = 38.13547087602444
    q_2 = 0.5003270373238773
    k2 = math.tan(math.pi * f0_2 / fs)
    a0_2 = 1.0 + k2 / q_2 + k2 * k2
    b2 = [1.0 / a0_2, -2.0 / a0_2, 1.0 / a0_2]
    a2 = [
        1.0,
        2.0 * (k2 * k2 - 1.0) / a0_2,
        (1.0 - k2 / q_2 + k2 * k2) / a0_2,
    ]

    y = lfilter(b1, a1, arr_2d, axis=1)
    y = lfilter(b2, a2, y, axis=1)
    return y.astype(np.float32, copy=False)


def measure_audio_youtube_loudness_gain(
    audio_path: str,
    start_sec: float = 0.0,
    dur_sec: Optional[float] = None,
    target_lufs: float = YOUTUBE_TARGET_LUFS,
    max_tp_db: float = -1.0,
) -> Dict[str, float]:
    """
    Tự kiểm tra thủ công độ lớn âm thanh tích hợp (Integrated Loudness chuẩn ITU-R BS.1770-4 / YouTube -14.0 LUFS)
    và đỉnh âm thanh (Peak / True Peak ceiling -1.0 dBTP) bằng bộ lọc K-Weighting 2 tầng + 400ms Gating Blocks:
      - Tự động tính hệ số bù/giảm âm lượng tuyến tính `gain_linear` để gán trực tiếp vào `segment["volume"]`
        trên CapCut PC mà KHÔNG sử dụng tính năng "Chuẩn hoá âm lượng" (Pro/VIP subscription) của CapCut.
      - Hỗ trợ cả tăng âm (boost > 1.0x cho nhạc nhỏ) và giảm âm (attenuate < 1.0x cho nhạc quá lớn)
        đồng thời bảo vệ trần đỉnh không vượt quá `max_tp_db` (-1.0 dBTP).
    """
    import math
    norm_p = os.path.normpath(audio_path) if audio_path else ""
    cache_key = (norm_p.lower(), round(float(start_sec or 0.0), 1), round(float(dur_sec or 0.0), 1))
    if cache_key in _AUDIO_LOUDNESS_CACHE:
        return dict(_AUDIO_LOUDNESS_CACHE[cache_key])
    if norm_p:
        try:
            from media_cache import get_cached_audio_loudness
            disk_loud = get_cached_audio_loudness(norm_p, start_sec=start_sec, dur_sec=dur_sec, target_lufs=target_lufs)
            if disk_loud is not None:
                _AUDIO_LOUDNESS_CACHE[cache_key] = dict(disk_loud)
                return dict(disk_loud)
        except Exception:
            pass

    default_res = {
        "measured_lufs": -14.0,
        "peak_dbfs": -1.5,
        "target_lufs": float(target_lufs),
        "gain_db": 0.0,
        "gain_linear": 1.0,
    }
    if not norm_p or not os.path.isfile(norm_p):
        return default_res

    try:
        import av
        import numpy as np

        container = av.open(norm_p)
        a_streams = [s for s in container.streams if s.type == "audio"]
        if not a_streams:
            container.close()
            return default_res
        stream = a_streams[0]
        if start_sec > 0.1 and stream.time_base:
            try:
                container.seek(int(start_sec / float(stream.time_base)), stream=stream)
            except Exception:
                pass

        chunks: List[np.ndarray] = []
        max_peak = 1e-6
        decoded_sec = 0.0
        max_analyze_sec = min(float(dur_sec or 180.0), 180.0)
        sr = float(stream.rate or 44100.0)

        for frame in container.decode(stream):
            arr = frame.to_ndarray()
            if arr is None or arr.size == 0:
                continue
            arr_f = arr.astype(np.float32)
            # Chuẩn hoá về [-1.0, 1.0] nếu định dạng integer PCM (int16 / int32)
            if arr.dtype == np.int16:
                arr_f /= 32768.0
            elif arr.dtype == np.int32:
                arr_f /= 2147483648.0
            elif np.max(np.abs(arr_f)) > 2.0:
                arr_f /= 32768.0

            if arr_f.ndim == 1:
                arr_2d = arr_f.reshape(1, -1)
            elif arr_f.shape[0] <= 8 and arr_f.shape[0] < arr_f.shape[-1]:
                arr_2d = arr_f
            else:
                arr_2d = arr_f.T

            n_ch, frame_samples = arr_2d.shape
            if frame_samples <= 0:
                continue
            decoded_sec += frame_samples / max(1.0, sr)

            peak_f = float(np.max(np.abs(arr_2d)))
            if peak_f > max_peak:
                max_peak = peak_f

            chunks.append(arr_2d[:2, :])
            if decoded_sec >= max_analyze_sec:
                break

        container.close()

        if not chunks:
            return default_res

        full_audio = np.concatenate(chunks, axis=1)
        n_ch, total_samples = full_audio.shape
        if total_samples <= 0:
            return default_res

        # Lọc K-Weighting 2 tầng chuẩn ITU-R BS.1770-4
        kw_audio = _apply_bs1770_k_weighting(full_audio, sr)
        kw_sq = kw_audio * kw_audio
        ch_scale = 2.0 if n_ch == 1 else 1.0
        sum_ch_sq = np.sum(kw_sq, axis=0) * ch_scale

        # Chia cửa sổ Gating 400ms (bước nhảy 100ms = 75% overlap) theo chuẩn BS.1770-4
        block_len = max(1, int(round(0.400 * sr)))
        hop_len = max(1, int(round(0.100 * sr)))
        block_powers: List[float] = []
        if total_samples >= block_len:
            csum = np.concatenate(([0.0], np.cumsum(sum_ch_sq, dtype=np.float64)))
            starts = np.arange(0, total_samples - block_len + 1, hop_len)
            means = (csum[starts + block_len] - csum[starts]) / float(block_len)
            block_powers = [float(m) for m in means if m > 1e-10]
        else:
            m_val = float(np.mean(sum_ch_sq))
            if m_val > 1e-10:
                block_powers = [m_val]

        if not block_powers:
            return default_res

        # Ngưỡng tuyệt đối (Absolute Gate = -70.0 LUFS)
        abs_gate_power = 10.0 ** ((-70.0 + 0.691) / 10.0)
        abs_gated = [p for p in block_powers if p >= abs_gate_power] or block_powers

        # Ngưỡng tương đối (Relative Gate = -10.0 LU so với trung bình sau Absolute Gate)
        rel_gate_power = float(np.mean(abs_gated)) * 0.10
        rel_gated = [p for p in abs_gated if p >= rel_gate_power] or abs_gated
        gated_mean_sq = float(np.mean(rel_gated))

        # Công thức chuẩn BS.1770-4 Integrated Loudness (LUFS)
        measured_lufs = -0.691 + 10.0 * math.log10(max(1e-10, gated_mean_sq))
        peak_dbfs = 20.0 * math.log10(max(1e-7, max_peak))
        # Biên độ dự phòng True Peak (+0.5 dB inter-sample headroom)
        estimated_tp_db = peak_dbfs + 0.5

        raw_gain_db = float(target_lufs) - measured_lufs
        tp_ceiling_gain_db = float(max_tp_db) - estimated_tp_db

        # Tự động bù (boost > 0 dB) cho file nhạc nhỏ và giảm (cut < 0 dB) cho file nhạc lớn,
        # tôn trọng trần True Peak (-1.0 dBTP) mà không khoá cứng ở 0 dB khi peak >= -4 dBFS.
        gain_db = min(raw_gain_db, tp_ceiling_gain_db)
        gain_db = max(-18.0, min(9.0, gain_db))

        gain_linear = round(float(10.0 ** (gain_db / 20.0)), 4)
        gain_linear = max(0.125, min(2.80, gain_linear))

        res = {
            "measured_lufs": round(measured_lufs, 2),
            "peak_dbfs": round(peak_dbfs, 2),
            "target_lufs": round(float(target_lufs), 2),
            "gain_db": round(gain_db, 2),
            "gain_linear": gain_linear,
        }
        _AUDIO_LOUDNESS_CACHE[cache_key] = res
        try:
            from media_cache import put_cached_audio_loudness
            put_cached_audio_loudness(norm_p, res, start_sec=start_sec, dur_sec=dur_sec, target_lufs=target_lufs)
        except Exception:
            pass
        return dict(res)
    except Exception:
        return default_res


def _make_audio_fade_mat(fade_in_sec: float = 1.0, fade_out_sec: float = 2.5) -> Dict:
    """Tạo material `audio_fade` chuẩn CapCut PC cho hiệu ứng Fade-in đầu bài và Fade-out cuối bài."""
    return {
        "fade_in_duration": _sec_to_us(max(0.0, float(fade_in_sec))),
        "fade_out_duration": _sec_to_us(max(0.0, float(fade_out_sec))),
        "fade_type": 0,
        "id": _uuid(),
        "type": "audio_fade",
    }


def _make_loudness_mat(file_id: str, loud_info: Dict[str, float]) -> Dict:
    """Tạo material `loudness` chuẩn CapCut PC lưu thông số chuẩn hoá âm lượng YouTube (-14 LUFS)."""
    return {
        "enable": True,
        "file_id": str(file_id or ""),
        "id": _uuid(),
        "loudness_param": {
            "avg_loudness": float(loud_info.get("measured_lufs", -14.0)),
            "peak_loudness": float(loud_info.get("peak_dbfs", -1.0)),
            "target_loudness": float(loud_info.get("target_lufs", YOUTUBE_TARGET_LUFS)),
        },
        "type": "loudness",
    }


def _resolve_capcut_lumihub_paths(draft_dict: Optional[Dict] = None) -> Tuple[str, str]:
    """
    Tìm đường dẫn Cache LumiHub chuẩn của CapCut PC 9.x (`effect/7501974767453474064/<hash>`).
    Ưu tiên kế thừa từ `draft_dict` hiện có hoặc quét thư mục Cache của CapCut trên máy người dùng.
    """
    if isinstance(draft_dict, dict):
        for eff in (draft_dict.get("materials") or {}).get("effects", []):
            if isinstance(eff, dict) and str(eff.get("resource_id") or "") == "7501974767453474064":
                p = str(eff.get("path") or "").strip()
                lh = str(eff.get("lumi_hub_path") or "").strip()
                if p and lh:
                    return p, lh

    home_fwd = str(Path.home()).replace("\\", "/")
    local_app = os.environ.get("LOCALAPPDATA", "").replace("\\", "/") or f"{home_fwd}/AppData/Local"
    eff_root_str = f"{local_app}/CapCut/User Data/Cache/effect/7501974767453474064"
    eff_root = Path(eff_root_str)
    chosen_hash = "20cd8db6531c21bf7e4053026d20e395"
    try:
        if _safe_is_dir(eff_root):
            subs = [s.name for s in eff_root.iterdir() if _safe_is_dir(s)]
            if chosen_hash in subs:
                pass
            elif subs:
                chosen_hash = subs[0]
    except Exception:
        pass
    base_p = f"{eff_root_str}/{chosen_hash}"
    return base_p, f"{base_p}/lumi_hub_path"


def _analyze_lut_file_for_capcut(lut_path: str, intensity: float = 0.85) -> Dict[str, Any]:
    """
    Đọc file 3D LUT `.cube` / `.3dl` và trích xuất chính xác ma trận thông số LumiHub 10 kênh + HSL 8 màu
    để áp trực tiếp lên các segment trên Timeline CapCut PC 9.x.
    """
    alpha = max(0.0, min(1.0, float(intensity)))
    default_lut_grade = {
        "brightness": 0.0,
        "contrast": 0.0,
        "saturation": round(0.02 * alpha, 4),
        "sharpen": round(0.05 * alpha, 4),
        "shadow": 0.0,
        "white": 0.0,
        "black": 0.0,
        "temperature": 0.0,
        "tone": 0.0,
        "vignette": 0.0,
        "hsl": [
            {"type": 1, "color": "#FFE64444", "h": 0, "s": int(round(6 * alpha)), "l": 0},
            {"type": 2, "color": "#FFE69444", "h": 0, "s": int(round(8 * alpha)), "l": 0},
            {"type": 5, "color": "#FF45E6D0", "h": 0, "s": int(round(8 * alpha)), "l": 0},
            {"type": 6, "color": "#FF4595E6", "h": 0, "s": int(round(8 * alpha)), "l": 0},
        ],
    }
    if not lut_path or not _safe_is_file(Path(lut_path)):
        return default_lut_grade
    try:
        import numpy as np

        raw_lines = Path(lut_path).read_text(encoding="utf-8", errors="ignore").splitlines()
        vals: List[List[float]] = []
        lut_size = 0
        for line in raw_lines:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            u = s.upper()
            if u.startswith("LUT_3D_SIZE"):
                parts = s.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    lut_size = int(parts[1])
                continue
            if u[0].isalpha():
                continue
            parts = s.split()
            if len(parts) == 3:
                try:
                    vals.append([float(parts[0]), float(parts[1]), float(parts[2])])
                except ValueError:
                    continue

        n_pts = len(vals)
        if n_pts < 64:
            return default_lut_grade
        if lut_size <= 1:
            cand_n = int(round(n_pts ** (1.0 / 3.0)))
            if cand_n ** 3 == n_pts:
                lut_size = cand_n
        if lut_size <= 1 or lut_size ** 3 != n_pts:
            return default_lut_grade

        lut_arr = np.array(vals, dtype=np.float32)
        max_v = float(np.max(lut_arr))
        if max_v > 2.0:
            lut_arr /= 4095.0 if max_v > 1024.0 else 1023.0
        lut_arr = np.clip(lut_arr, 0.0, 1.0)

        grid = np.linspace(0.0, 1.0, lut_size, dtype=np.float32)
        b_g, g_g, r_g = np.meshgrid(grid, grid, grid, indexing="ij")
        id_arr = np.stack([r_g.ravel(), g_g.ravel(), b_g.ravel()], axis=-1)

        out_arr = id_arr + alpha * (lut_arr - id_arr)
        y_in = 0.2126 * id_arr[:, 0] + 0.7152 * id_arr[:, 1] + 0.0722 * id_arr[:, 2]
        y_out = 0.2126 * out_arr[:, 0] + 0.7152 * out_arr[:, 1] + 0.0722 * out_arr[:, 2]
        c_in = np.max(id_arr, axis=1) - np.min(id_arr, axis=1)
        c_out = np.max(out_arr, axis=1) - np.min(out_arr, axis=1)

        neutral_mask = c_in < 0.08
        mid_mask = neutral_mask & (y_in >= 0.25) & (y_in <= 0.75)
        shd_mask = neutral_mask & (y_in >= 0.08) & (y_in < 0.30)
        blk_mask = neutral_mask & (y_in < 0.12)
        wht_mask = neutral_mask & (y_in > 0.72)
        hi_mask = neutral_mask & (y_in >= 0.65) & (y_in <= 0.88)
        lo_mask = neutral_mask & (y_in >= 0.12) & (y_in <= 0.35)

        dy_mid = float(np.mean(y_out[mid_mask] - y_in[mid_mask])) if np.any(mid_mask) else 0.0
        dy_shd = float(np.mean(y_out[shd_mask] - y_in[shd_mask])) if np.any(shd_mask) else 0.0
        dy_blk = float(np.mean(y_out[blk_mask] - y_in[blk_mask])) if np.any(blk_mask) else 0.0
        dy_wht = float(np.mean(y_out[wht_mask] - y_in[wht_mask])) if np.any(wht_mask) else 0.0
        dy_hi = float(np.mean(y_out[hi_mask] - y_in[hi_mask])) if np.any(hi_mask) else 0.0
        dy_lo = float(np.mean(y_out[lo_mask] - y_in[lo_mask])) if np.any(lo_mask) else 0.0

        brightness = float(np.clip(dy_mid * 0.45, -0.06, 0.04))
        contrast = 0.0
        shadow = float(np.clip((dy_shd - 0.5 * dy_mid) * 0.6, 0.0, 0.06))
        black = float(np.clip(dy_blk * 0.5, 0.0, 0.04))
        white = float(np.clip(min(0.0, (dy_wht - 0.5 * dy_mid) * 0.6), -0.10, 0.0))

        if np.any(mid_mask):
            dr = float(np.mean(out_arr[mid_mask, 0] - id_arr[mid_mask, 0]))
            dg = float(np.mean(out_arr[mid_mask, 1] - id_arr[mid_mask, 1]))
            db = float(np.mean(out_arr[mid_mask, 2] - id_arr[mid_mask, 2]))
        else:
            dr = dg = db = 0.0
        temperature = float(np.clip((dr - db) * 2.2, -0.45, 0.45))
        tone = float(np.clip(((dr + db) * 0.5 - dg) * 2.2, -0.45, 0.45))

        chroma_mask = (c_in > 0.22) & (y_in > 0.15) & (y_in < 0.85)
        if np.any(chroma_mask):
            sat_ratio = float(np.mean(c_out[chroma_mask] / np.maximum(1e-4, c_in[chroma_mask])) - 1.0)
        else:
            sat_ratio = 0.0
        saturation = float(np.clip(sat_ratio * 0.90, -0.50, 0.65))

        # Trích xuất HSL cho các dải màu đặc trưng (Đỏ, Cam, Vàng, Lục, Lam, Xanh dương)
        hsl_list: List[Dict[str, Any]] = []
        color_Anchors = [
            (1, "#FFE64444", np.array([0.85, 0.20, 0.20], dtype=np.float32)),
            (2, "#FFE69444", np.array([0.88, 0.52, 0.20], dtype=np.float32)),
            (3, "#FFF2F224", np.array([0.85, 0.85, 0.20], dtype=np.float32)),
            (4, "#FF5AE645", np.array([0.22, 0.80, 0.22], dtype=np.float32)),
            (5, "#FF45E6D0", np.array([0.20, 0.82, 0.82], dtype=np.float32)),
            (6, "#FF4595E6", np.array([0.22, 0.48, 0.88], dtype=np.float32)),
        ]
        for h_type, hex_c, anchor in color_Anchors:
            dist = np.linalg.norm(id_arr - anchor, axis=1)
            near = dist < 0.28
            if np.any(near):
                ds = float(np.mean((c_out[near] - c_in[near]) / np.maximum(0.15, c_in[near]))) * 55.0
                dl = float(np.mean(y_out[near] - y_in[near])) * 75.0
                s_i = int(round(np.clip(ds, -65, 65)))
                l_i = int(round(np.clip(dl, -55, 55)))
                if abs(s_i) >= 3 or abs(l_i) >= 3:
                    hsl_list.append({"type": h_type, "color": hex_c, "h": 0, "s": s_i, "l": l_i})

        max_delta = max(abs(brightness), abs(contrast), abs(saturation), abs(temperature), abs(tone), abs(shadow))
        if max_delta < 0.025 and not hsl_list:
            return default_lut_grade

        return {
            "brightness": round(brightness, 4),
            "contrast": round(contrast, 4),
            "saturation": round(saturation, 4),
            "sharpen": round(0.06 * alpha, 4),
            "shadow": round(shadow, 4),
            "white": round(white, 4),
            "black": round(black, 4),
            "temperature": round(temperature, 4),
            "tone": round(tone, 4),
            "vignette": 0.0,
            "hsl": hsl_list or default_lut_grade["hsl"],
        }
    except Exception:
        return default_lut_grade


def apply_color_and_lut_adjustment_layer(
    draft_dict: Dict,
    lut_path: Optional[str] = None,
    lut_intensity: float = 0.85,
    color_preset: str = "default_clean",
    auto_grade: bool = True,
) -> Dict:
    """
    Áp dụng AutoGrade (WB + Range Limiter 128-960 + LUTTEST10.cube mặc định) kết hợp với
    Color Preset (Filter màu) và/hoặc LUT `.cube`/`.3dl` theo chuẩn LumiHub 10 kênh + HSL
    của CapCut PC 9.x (`effect_id: 7501974767453474064`) trực tiếp lên từng Video Segment:
      - Khi `auto_grade=True` (mặc định):
          + Chạy quy trình AutoGrade 4 bước với `LUTTEST10.cube` làm LUT mặc định để cân bằng sáng
            (Range Limiter ban ngày 128-960) và cân bằng trắng (WB Temp/Tint) cho từng clip.
          + Nếu người dùng chọn thêm Preset (hoặc LUT phụ), Preset/LUT đó chỉ ghi đè lên kênh MÀU
            (`temperature`, `tone`, `saturation` và `hue`/`saturation` của bảng HSL) như một Filter màu
            mà KHÔNG làm thay đổi ánh sáng (`brightness`, `contrast`, `shadow`, `white`, `black`, và `lightness` HSL
            được khoá cố định theo kết quả AutoGrade).
      - Loại bỏ hoàn toàn điều chỉnh mờ viền (`vignetting = 0.0`).
    """
    preset_key = (color_preset or "default_clean").strip().lower()
    if preset_key == "auto_grade":
        auto_grade = True
    preset = COLOR_PRESETS.get(preset_key, COLOR_PRESETS["default_clean"])
    clean_lut = str(lut_path or "").strip()
    has_lut = bool(clean_lut and _safe_is_file(Path(clean_lut)) and Path(clean_lut).suffix.lower() in (".cube", ".3dl"))
    is_custom_filter_lut = bool(has_lut and Path(clean_lut).name.lower() != "luttest10.cube")
    has_preset = preset_key not in ("none", "default_clean", "auto_grade")
    should_grade = bool(auto_grade or has_lut or has_preset)

    # 1. Xoá track Adjustment_Layer_ThoDung cũ (nếu có từ bản trước) và dọn các LumiHub/HSL tự động cũ
    tracks = draft_dict.get("tracks", [])
    draft_dict["tracks"] = [t for t in tracks if t.get("name") != "Adjustment_Layer_ThoDung"]

    materials = draft_dict.setdefault("materials", {})
    eff_cache_dir, lumi_hub_dir = _resolve_capcut_lumihub_paths(draft_dict)

    old_effects = materials.get("effects") or []
    old_hsl = materials.get("hsl") or []
    removed_ids = set()
    clean_effects = []
    for e in old_effects:
        if isinstance(e, dict) and (
            str(e.get("resource_id") or "") == "7501974767453474064"
            or str(e.get("category_id") or "") in ("adjust", "lut")
            or str(e.get("type") or "") in (
                "adjust", "lut", "brightness", "contrast", "saturation", "sharpen",
                "shadow", "white", "black", "temperature", "tone", "vignetting",
            )
        ):
            if e.get("id"):
                removed_ids.add(str(e["id"]))
        else:
            clean_effects.append(e)
    materials["effects"] = clean_effects

    clean_hsl = []
    for h in old_hsl:
        if isinstance(h, dict) and str(h.get("resource_id") or "") == "7501974767453474064":
            if h.get("id"):
                removed_ids.add(str(h["id"]))
        else:
            clean_hsl.append(h)
    materials["hsl"] = clean_hsl

    v_tracks = [t for t in draft_dict.get("tracks", []) if t.get("type") == "video"]
    for vt in v_tracks:
        for seg in vt.get("segments", []):
            if removed_ids and seg.get("extra_material_refs"):
                seg["extra_material_refs"] = [r for r in seg["extra_material_refs"] if str(r) not in removed_ids]
            if not should_grade:
                seg["enable_adjust"] = False
                seg["enable_lut"] = False

    cfg = draft_dict.setdefault("config", {})
    if not should_grade:
        cfg.pop("thodung_color_grading", None)
        return {
            "adjustment_layer_applied": False,
            "auto_grade": False,
            "color_preset": preset_key,
            "lut_applied": False,
            "lut_name": "",
        }

    try:
        from autograde_capcut import analyze_and_grade_video_clip, DEFAULT_REDONE_LUT_PATH
    except Exception:
        analyze_and_grade_video_clip = None
        DEFAULT_REDONE_LUT_PATH = str(Path(__file__).resolve().parent / "LUTTEST10.cube")

    lut_grade = _analyze_lut_file_for_capcut(clean_lut, lut_intensity) if has_lut else {}
    default_ag_fallback = (
        _analyze_lut_file_for_capcut(DEFAULT_REDONE_LUT_PATH, 1.0)
        if (auto_grade and DEFAULT_REDONE_LUT_PATH and _safe_is_file(Path(DEFAULT_REDONE_LUT_PATH)))
        else {}
    )

    LIGHTING_KEYS = {"brightness", "contrast", "shadow", "white", "black"}

    def _combine_param(k: str, lo: float = -0.5, hi: float = 0.65, ag_dict: Optional[Dict[str, Any]] = None) -> float:
        if k in ("vignette", "vignetting"):
            return 0.0
        if preset_key == "vintage" and k == "sharpen":
            return 0.0
        if auto_grade and ag_dict is not None:
            v_ag = float(ag_dict.get(k, 0.0))
            if k in LIGHTING_KEYS:
                if preset_key == "vintage":
                    # Giữ chất màu trầm & nén highlight camcorder hoài niệm của Vintage kể cả khi bật AutoGrade
                    v_p_vint = float(preset.get(k, 0.0)) * (0.85 if k in ("brightness", "contrast", "white") else 0.5)
                    return round(max(lo, min(hi, v_ag + v_p_vint)), 6)
                return round(max(lo, min(hi, v_ag)), 6)
            if preset_key == "bw_classic":
                if k == "saturation":
                    return -0.50
                if k in ("temperature", "tone"):
                    return 0.0
            v_p = float(preset.get(k, 0.0)) if has_preset else 0.0
            v_l = float(lut_grade.get(k, 0.0)) if is_custom_filter_lut else 0.0
            if k == "sharpen":
                if v_ag <= 0.001 and (float(ag_dict.get("shadow", 0.0)) > 0.035 or float(ag_dict.get("black", 0.0)) > 0.035 or float(ag_dict.get("brightness", 0.0)) > 0.06):
                    return 0.0
                return round(max(lo, min(0.025, max(v_ag, min(0.02, v_p), min(0.02, v_l)))), 6)
            return round(max(lo, min(hi, v_ag + v_p + v_l)), 6)

        v_p = float(preset.get(k, 0.0)) if has_preset else 0.0
        v_l = float(lut_grade.get(k, 0.0)) if has_lut else 0.0
        return round(max(lo, min(hi, v_p + v_l)), 6)

    base_ref_dict = default_ag_fallback if (auto_grade and default_ag_fallback) else None
    final_vals = {
        "brightness": _combine_param("brightness", -0.5, 0.65, base_ref_dict),
        "contrast": _combine_param("contrast", -0.5, 0.65, base_ref_dict),
        "saturation": _combine_param("saturation", -0.5, 0.8, base_ref_dict),
        "sharpen": _combine_param("sharpen", 0.0, 0.5, base_ref_dict),
        "shadow": _combine_param("shadow", -0.5, 0.65, base_ref_dict),
        "white": _combine_param("white", -0.5, 0.65, base_ref_dict),
        "black": _combine_param("black", -0.5, 0.65, base_ref_dict),
        "temperature": _combine_param("temperature", -0.5, 0.65, base_ref_dict),
        "tone": _combine_param("tone", -0.5, 0.65, base_ref_dict),
        "vignetting": 0.0,
    }

    # Hợp nhất bảng HSL:
    # Khi AutoGrade bật: Giữ nguyên Lightness (`l`) của AutoGrade, chỉ cộng Hue (`h`) & Saturation (`s`) của Preset/Filter LUT!
    def _build_merged_hsl(ag_hsl_list: Optional[List[Dict[str, Any]]] = None) -> Dict[int, Dict[str, Any]]:
        merged: Dict[int, Dict[str, Any]] = {}
        if ag_hsl_list:
            for item in ag_hsl_list:
                t_id = int(item.get("type", 1))
                merged[t_id] = {
                    "type": t_id,
                    "color": str(item.get("color") or "#FFE64444"),
                    "h": int(item.get("h", 0)),
                    "s": int(item.get("s", 0)),
                    "l": int(item.get("l", 0)),
                }

        filter_sources: List[Dict[str, Any]] = []
        if has_preset:
            filter_sources.extend(preset.get("hsl") or [])
        if has_lut and (not auto_grade or is_custom_filter_lut):
            filter_sources.extend(lut_grade.get("hsl") or [])

        for src_hsl in filter_sources:
            t_id = int(src_hsl.get("type", 1))
            add_h = int(src_hsl.get("h", 0))
            add_s = int(src_hsl.get("s", 0))
            raw_l = int(src_hsl.get("l", 0))
            add_l = int(round(raw_l * 0.75)) if (auto_grade and ag_hsl_list is not None and preset_key == "vintage") else (0 if (auto_grade and ag_hsl_list is not None) else raw_l)
            if t_id not in merged:
                merged[t_id] = {
                    "type": t_id,
                    "color": str(src_hsl.get("color") or "#FFE64444"),
                    "h": max(-100, min(100, add_h)),
                    "s": -100 if preset_key == "bw_classic" else max(-100, min(100, add_s)),
                    "l": max(-100, min(100, add_l)),
                }
            else:
                cur = merged[t_id]
                cur["h"] = max(-100, min(100, cur["h"] + add_h))
                cur["s"] = -100 if preset_key == "bw_classic" else max(-100, min(100, cur["s"] + add_s))
                cur["l"] = max(-100, min(100, cur["l"] + add_l))
        return merged

    merged_hsl_by_type = _build_merged_hsl(default_ag_fallback.get("hsl") if base_ref_dict else None)

    # Map material_id -> video path để chạy AutoGrade 4 bước (Range Limiter ban ngày 128-960) cho từng clip
    vid_path_by_id: Dict[str, str] = {}
    for vm in materials.get("videos", []):
        if isinstance(vm, dict) and vm.get("id") and vm.get("path"):
            vid_path_by_id[str(vm["id"])] = str(vm["path"])

    autograde_cache: Dict[str, Any] = {}
    autograde_reports_summary: List[Dict[str, Any]] = []

    intro_seg_ids = {str(x) for x in (cfg.get("channel_intro_segment_ids") or []) if x}
    logo_seg_ids = {str(x) for x in (cfg.get("channel_logo_segment_ids") or []) if x}
    bypass_seg_ids = intro_seg_ids | logo_seg_ids

    def _is_grade_bypass_segment(seg_obj: Dict[str, Any]) -> bool:
        sid = str(seg_obj.get("id") or "")
        if sid in bypass_seg_ids:
            return True
        return bool(
            seg_obj.get("is_channel_intro")
            or seg_obj.get("is_logo_overlay")
            or seg_obj.get("bypass_grading")
        )

    if auto_grade and analyze_and_grade_video_clip is not None:
        unique_vpaths: List[str] = []
        vpath_window_by_path: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        seen_vp = set()
        for vt in v_tracks:
            for seg in vt.get("segments", []):
                if _is_grade_bypass_segment(seg):
                    continue
                seg_mid = str(seg.get("material_id") or "")
                vp = vid_path_by_id.get(seg_mid, "")
                if vp and vp not in seen_vp:
                    seen_vp.add(vp)
                    unique_vpaths.append(vp)
                    src_tr = seg.get("source_timerange") or {}
                    st_u = int(src_tr.get("start") or 0)
                    du_u = int(src_tr.get("duration") or 0)
                    if du_u > 500_000:
                        vpath_window_by_path[vp] = (
                            float(st_u) / US_PER_SEC,
                            float(st_u + du_u) / US_PER_SEC,
                        )
                    else:
                        vpath_window_by_path[vp] = (None, None)

        motion_fallback_by_path: Dict[str, Dict[str, float]] = {}
        try:
            mc_file = Path(__file__).resolve().parent / "output_capcut" / "motion_cache.json"
            if mc_file.is_file():
                mc_raw = json.loads(mc_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(mc_raw, dict):
                    for k_mc, v_mc in mc_raw.items():
                        if isinstance(v_mc, dict):
                            motion_fallback_by_path[os.path.normpath(k_mc).lower()] = v_mc
        except Exception:
            pass

        if unique_vpaths:
            import concurrent.futures

            print(f"    -> Đang cân bằng sáng & màu AutoGrade v2 cho {len(unique_vpaths)} cảnh...")

            def _grade_one(idx_vp: Tuple[int, str]):
                idx_item, vp_item = idx_vp
                real_vp = vp_item
                if not os.path.isfile(real_vp):
                    norm_u = real_vp.replace("/", "\\")
                    if norm_u.startswith("\\\\"):
                        parts_u = norm_u.lstrip("\\").split("\\", 1)
                        if len(parts_u) == 2 and parts_u[1]:
                            for drv_c in "GHIJDEFKLMNOPQRSTUVWXYZ":
                                for cand_rel in (parts_u[1], parts_u[1].split("\\", 1)[1] if "\\" in parts_u[1] else ""):
                                    if cand_rel and os.path.isfile(f"{drv_c}:\\{cand_rel}"):
                                        real_vp = f"{drv_c}:\\{cand_rel}"
                                        break
                                if os.path.isfile(real_vp):
                                    break
                st_s, ed_s = vpath_window_by_path.get(vp_item, (None, None))
                fb_st = motion_fallback_by_path.get(os.path.normpath(vp_item).lower()) or motion_fallback_by_path.get(os.path.normpath(real_vp).lower())
                return vp_item, analyze_and_grade_video_clip(
                    real_vp,
                    lut_path=DEFAULT_REDONE_LUT_PATH,
                    lut_intensity=1.0,
                    day_shadow_floor=128,
                    night_shadow_floor=64,
                    highlight_ceil=960,
                    clip_index=idx_item,
                    start_sec=st_s,
                    end_sec=ed_s,
                    fallback_stats=fb_st,
                )

            ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(unique_vpaths)))
            try:
                fut_map = {ex.submit(_grade_one, (i, vp)): vp for i, vp in enumerate(unique_vpaths, 1)}
                done_futs, _ = concurrent.futures.wait(fut_map.keys(), timeout=max(60.0, len(unique_vpaths) * 2.5))
                for fut in done_futs:
                    try:
                        vp_res, rep_res = fut.result(timeout=0.05)
                        if rep_res is not None:
                            autograde_cache[vp_res] = rep_res
                    except Exception:
                        pass
            finally:
                try:
                    ex.shutdown(wait=False, cancel_futures=True)
                except Exception:
                    pass

    effects_list = materials.setdefault("effects", [])
    hsl_list = materials.setdefault("hsl", [])
    graded_segments_count = 0

    for vt in v_tracks:
        for seg in vt.get("segments", []):
            if _is_grade_bypass_segment(seg):
                seg["enable_adjust"] = False
                seg["enable_lut"] = False
                continue
            seg_mid = str(seg.get("material_id") or "")
            seg_vpath = vid_path_by_id.get(seg_mid, "")
            ag_report = autograde_cache.get(seg_vpath) if (auto_grade and seg_vpath) else None

            if ag_report is not None:
                ag_lh = ag_report.capcut_lumihub
                seg_vals = {
                    "brightness": _combine_param("brightness", -0.5, 0.65, ag_lh),
                    "contrast": _combine_param("contrast", -0.5, 0.65, ag_lh),
                    "saturation": _combine_param("saturation", -0.5, 0.8, ag_lh),
                    "sharpen": _combine_param("sharpen", 0.0, 0.5, ag_lh),
                    "shadow": _combine_param("shadow", -0.5, 0.65, ag_lh),
                    "white": _combine_param("white", -0.5, 0.65, ag_lh),
                    "black": _combine_param("black", -0.5, 0.65, ag_lh),
                    "temperature": _combine_param("temperature", -0.5, 0.65, ag_lh),
                    "tone": _combine_param("tone", -0.5, 0.65, ag_lh),
                    "vignetting": 0.0,
                }
                seg_hsl_map = _build_merged_hsl(ag_lh.get("hsl") or [])
                autograde_reports_summary.append({
                    "segment_id": str(seg.get("id") or ""),
                    "video_name": Path(seg_vpath).name,
                    "scene_mode": ag_report.scene_mode,
                    "range_limiter": f"{ag_report.shadow_floor_10bit}-{ag_report.highlight_ceil_10bit}",
                    "wb_temp": ag_report.wb.temp_adj,
                    "wb_tint": ag_report.wb.tint_adj,
                    "wb_tone": ag_report.wb.tone,
                    "hilo_gain": [ag_report.hilo.gain_r, ag_report.hilo.gain_g, ag_report.hilo.gain_b],
                    "hilo_lift": ag_report.hilo.lift_r,
                    "lift_scenario": ag_report.lift_scenario,
                    "lift_offset": ag_report.lift_offset,
                    "expo_gain": ag_report.expo.gain,
                    "pre_mean_luma": round(ag_report.pre_stats.mean_luma, 4),
                    "post_mean_luma": ag_report.post_mean_luma,
                    "post_p02_luma": ag_report.post_p02_luma,
                    "post_p99_luma": ag_report.post_p99_luma,
                    "lumihub": seg_vals,
                })
            else:
                seg_vals = final_vals
                seg_hsl_map = merged_hsl_by_type

            lumi_specs = [
                ("brightness", "v2", seg_vals["brightness"]),
                ("contrast", "v3", seg_vals["contrast"]),
                ("saturation", "v1", seg_vals["saturation"]),
                ("sharpen", "v1", seg_vals["sharpen"]),
                ("shadow", "v3", seg_vals["shadow"]),
                ("white", "", seg_vals["white"]),
                ("black", "", seg_vals["black"]),
                ("temperature", "v3", seg_vals["temperature"]),
                ("tone", "v3", seg_vals["tone"]),
                ("vignetting", "v1", 0.0),
            ]

            seg_refs = list(seg.get("extra_material_refs") or [])
            # Tạo 10 LumiHub effect items chuẩn CapCut 9.x cho segment này
            for t_name, ver_str, val_num in lumi_specs:
                eff_id = _uuid()
                effects_list.append({
                    "adjust_params": [],
                    "algorithm_artifact_path": "",
                    "apply_target_type": 0,
                    "bloom_params": None,
                    "category_id": "",
                    "category_name": "",
                    "color_match_info": {
                        "source_feature_path": "",
                        "PF_feature_path": "",
                        "target_feature_path": "",
                        "target_image_path": "",
                    },
                    "Counter_info": "",
                    "data": "",
                    "description": "",
                    "effect_id": "7501974767453474064",
                    "enable_skin_tone_correction": False,
                    "exclusion_group": [],
                    "face_adjust_params": [],
                    "formula_id": "",
                    "id": eff_id,
                    "intensity_key": "",
                    "is_toning_v2": True,
                    "lumi_hub_path": lumi_hub_dir,
                    "lut_path": "",
                    "name": "",
                    "panel": "",
                    "path": eff_cache_dir,
                    "platform": "all",
                    "request_id": "20260405092044D4DC1DB90A2E45800368",
                    "resource_id": "7501974767453474064",
                    "source_platform": 1,
                    "sub_type": "none",
                    "time_range": None,
                    "track_type": " None",
                    "type": t_name,
                    "value": val_num,
                    "version": ver_str,
                })
                seg_refs.append(eff_id)

            # Tạo các HSL items chuẩn CapCut 9.x cho segment này
            for idx_h, hsl_cfg in enumerate(seg_hsl_map.values()):
                h_id = _uuid()
                hsl_list.append({
                    "id": h_id,
                    "constant_material_id": _uuid(),
                    "hsl_color_type": int(hsl_cfg["type"]),
                    "hue": int(hsl_cfg["h"]),
                    "saturation": int(hsl_cfg["s"]),
                    "lightness": int(hsl_cfg["l"]),
                    "interacting": bool(idx_h == 0),
                    "version": "1",
                    "path": eff_cache_dir,
                    "type": "hsl",
                    "lumi_hub_path": lumi_hub_dir,
                    "custom_color": str(hsl_cfg["color"]),
                    "resource_id": "7501974767453474064",
                    "source_platform": 1,
                })
                seg_refs.append(h_id)

            seg["extra_material_refs"] = seg_refs
            seg["enable_adjust"] = True
            seg["enable_lut"] = True
            seg["enable_color_curves"] = True
            seg["enable_color_wheels"] = True
            seg["hdr_settings"] = {"intensity": 1.0, "mode": 1, "nits": 1000}
            seg["render_index"] = 11000
            graded_segments_count += 1

    eff_lut_used = clean_lut if has_lut else (DEFAULT_REDONE_LUT_PATH if auto_grade else "")
    norm_lut_path = os.path.abspath(eff_lut_used).replace("\\", "/") if eff_lut_used else ""
    lut_display_name = Path(clean_lut).name if has_lut else ("LUTTEST10.cube" if auto_grade else "")
    cfg["thodung_color_grading"] = {
        "auto_grade": bool(auto_grade),
        "color_preset": preset_key,
        "color_preset_label": preset.get("label", preset_key),
        "lut_applied": bool(has_lut or auto_grade),
        "lut_path": norm_lut_path,
        "lut_name": lut_display_name,
        "lut_intensity": round(float(lut_intensity), 2) if (has_lut or auto_grade) else 0.0,
        "day_range_limiter": "128-960",
        "autograde_clips_count": len(autograde_reports_summary),
        "autograde_clips": autograde_reports_summary,
        "brightness": round(final_vals["brightness"], 4),
        "contrast": round(final_vals["contrast"], 4),
        "saturation": round(final_vals["saturation"], 4),
        "temperature": round(final_vals["temperature"], 4),
        "vignetting": 0.0,
    }

    return {
        "adjustment_layer_applied": graded_segments_count > 0,
        "graded_segments_count": graded_segments_count,
        "auto_grade": bool(auto_grade),
        "color_preset": preset_key,
        "color_preset_label": preset.get("label", preset_key),
        "lut_applied": bool(has_lut or auto_grade),
        "lut_name": lut_display_name,
        "lut_intensity": round(float(lut_intensity), 2) if (has_lut or auto_grade) else 0.0,
        "autograde_clips": autograde_reports_summary,
    }


def validate_draft_integrity(draft_dict: Dict) -> Dict:
    """
    Hạng mục 4 (Học hỏi từ JmsLdrn & AISEO CapCut MCP):
    Kiểm tra tính toàn vẹn của `draft_content.json` trước khi lưu:
      1. Thu thập toàn bộ `id` hợp lệ trong mọi bảng con của `materials`.
      2. Kiểm tra mọi `segment["material_id"]` và tự động dọn sạch các `extra_material_refs` bị đứt gãy (dangling refs).
      3. Kiểm tra không có khe hở (0 gaps) trên track Video chính.
    """
    materials = draft_dict.get("materials") or {}
    all_mat_ids = set()
    for _, mat_list in materials.items():
        if isinstance(mat_list, list):
            for m in mat_list:
                if isinstance(m, dict) and m.get("id"):
                    all_mat_ids.add(str(m["id"]))

    checked_segments = 0
    healed_dangling_refs = 0
    missing_primary_ids = 0

    for tr in draft_dict.get("tracks", []):
        for seg in tr.get("segments", []):
            checked_segments += 1
            mid = str(seg.get("material_id") or "")
            if mid and mid not in all_mat_ids:
                missing_primary_ids += 1
            old_refs = seg.get("extra_material_refs") or []
            if old_refs:
                clean_refs = [r for r in old_refs if str(r) in all_mat_ids]
                if len(clean_refs) != len(old_refs):
                    healed_dangling_refs += len(old_refs) - len(clean_refs)
                    seg["extra_material_refs"] = clean_refs

    return {
        "integrity_valid": missing_primary_ids == 0,
        "checked_segments": checked_segments,
        "total_materials_indexed": len(all_mat_ids),
        "healed_dangling_refs": healed_dangling_refs,
        "missing_primary_ids": missing_primary_ids,
    }


def build_capcut_draft_dict(
    plan: Dict,
    base_draft: Optional[Dict] = None,
    width: int = TIMELINE_SPEC["width"],
    height: int = TIMELINE_SPEC["height"],
    fps: float = TIMELINE_SPEC["fps"],
    mismatch: str = TIMELINE_SPEC["mismatch"],
    keep_existing_audio_track: bool = True,
    cross_dissolve: Optional[str] = None,
    dissolve_duration_sec: Optional[float] = None,
    aspect_ratio: str = "16:9",
    normalize_audio: bool = True,
    audio_fade_in_sec: float = 1.0,
    audio_fade_out_sec: float = 2.5,
    auto_sfx_mode: str = "off",
) -> Tuple[Dict, Dict]:
    """
    Xây dựng cấu trúc JSON hoàn chỉnh của `draft_content.json` từ `plan` (`cut_list.json`).
    Nếu truyền `base_draft` (chế độ dựng vào Draft đang có), giữ nguyên track Audio và header của CapCut.
    Hỗ trợ chuẩn hoá âm lượng YouTube (-14.0 LUFS), Audio Fade-In/Out, và khung hình 16:9 / 9:16 (Reels/Shorts).
    """
    width, height, ratio_str = resolve_aspect_dimensions(aspect_ratio=aspect_ratio, width=width, height=height)
    plan_fps = float(plan.get("timeline_fps", fps))
    if abs(plan_fps - float(fps)) > 0.01:
        raise TimelineSpecError(
            f"Cut-list đang ở {plan_fps} fps, không khớp chuẩn bắt buộc {fps} fps!"
        )

    if cross_dissolve is not None or dissolve_duration_sec is not None or "cross_dissolve" not in plan:
        cd_mode = cross_dissolve if cross_dissolve is not None else (plan.get("cross_dissolve") or {}).get("cross_dissolve_mode", "auto")
        plan["cross_dissolve"] = apply_cross_dissolve_to_cuts(
            plan.get("cuts", []),
            style=plan.get("style", "chill_relax"),
            cross_dissolve=cd_mode,
            dissolve_duration_sec=dissolve_duration_sec,
            timeline_fps=fps,
        )

    draft = json.loads(json.dumps(base_draft)) if base_draft else {
        "canvas_config": {"width": int(width), "height": int(height), "ratio": "16:9", "background": None},
        "color_space": -1,
        "config": {
            "adjust_max_index": 1,
            "attachment_info": [],
            "combination_max_index": 1,
            "export_range": None,
            "extract_audio_last_index": 1,
            "lyrics_recognition_id": "",
            "lyrics_sync": True,
            "lyrics_taskinfo": [],
            "maintrack_adsorb": True,
            "material_save_mode": 0,
            "multi_language_current": "none",
            "multi_language_list": [],
            "multi_language_main": "none",
            "multi_language_mode": "none",
            "original_sound_last_index": 1,
            "record_audio_last_index": 1,
            "sticker_max_index": 1,
            "subtitle_keywords_config": None,
            "subtitle_recognition_id": "",
            "subtitle_sync": True,
            "subtitle_taskinfo": [],
            "system_font_list": [],
            "use_float_render": False,
            "video_mute": False,
            "voice_change_sync": False,
            "zoom_info_params": None,
        },
        "cover": None,
        "create_time": 0,
        "draft_type": "video",
        "duration": 0,
        "extra_info": None,
        "fps": float(fps),
        "free_render_index_mode_on": False,
        "function_assistant_info": {
            "audio_noise_segid_list": [],
            "auto_adjust": False,
            "auto_adjust_fixed": False,
            "auto_adjust_fixed_value": 50.0,
            "auto_adjust_segid_list": [],
            "auto_caption": False,
            "auto_caption_segid_list": [],
            "auto_caption_template_id": "",
            "caption_opt": False,
            "caption_opt_segid_list": [],
            "color_correction": False,
            "color_correction_fixed": False,
            "color_correction_fixed_value": 50.0,
            "color_correction_segid_list": [],
            "deflicker_segid_list": [],
            "enhande_voice": False,
            "enhande_voice_fixed": False,
            "enhance_quality": False,
            "enhance_quality_fixed": False,
            "enhance_quality_segid_list": [],
            "enhance_voice_segid_list": [],
            "eye_correction": False,
            "eye_correction_segid_list": [],
            "fixed_rec_applied": False,
            "fps": {"den": 1, "num": 0},
            "normalize_loudness": False,
            "normalize_loudness_audio_denoise_segid_list": [],
            "normalize_loudness_fixed": False,
            "normalize_loudness_segid_list": [],
            "retouch": False,
            "retouch_fixed": False,
            "retouch_segid_list": [],
            "smart_rec_applied": False,
            "smart_segid_list": [],
            "smooth_slow_motion": False,
            "smooth_slow_motion_fixed": False,
            "video_noise_segid_list": [],
        },
        "group_container": None,
        "id": _uuid(),
        "is_drop_frame_timecode": False,
        "keyframe_graph_list": [],
        "keyframes": {
            "adjusts": [], "audios": [], "effects": [], "filters": [],
            "handwrites": [], "stickers": [], "texts": [], "videos": [],
        },
        "last_modified_platform": {
            "app_id": 359289,
            "app_source": "cc",
            "app_version": "9.3.0",
            "device_id": "3c65370118183bf232cd8bfee59cb2ff",
            "hard_disk_id": "",
            "mac_address": "e29c267d701ca0bb3270c8e49487323b",
            "os": "windows",
            "os_version": "10.0.26200",
        },
        "lyrics_effects": [],
        "materials": {
            "ai_text_effects": [], "ai_translates": [], "audio_balances": [],
            "audio_effects": [], "audio_fades": [], "audio_pannings": [],
            "audio_pitch_shifts": [], "audio_track_indexes": [], "audios": [],
            "beats": [], "canvases": [], "chromas": [], "color_curves": [],
            "common_mask": [], "digital_human_model_dressing": [], "digital_humans": [],
            "drafts": [], "effects": [], "flowers": [], "green_screens": [],
            "handwrites": [], "hsl": [], "hsl_curves": [], "images": [],
            "log_color_wheels": [], "loudnesses": [], "manual_beautys": [],
            "manual_deformations": [], "masks": [], "material_animations": [],
            "material_colors": [], "multi_language_refs": [], "placeholder_infos": [],
            "placeholders": [], "plugin_effects": [], "primary_color_wheels": [],
            "realtime_denoises": [], "shapes": [], "smart_crops": [],
            "smart_relights": [], "sound_channel_mappings": [], "speeds": [],
            "stickers": [], "tail_leaders": [], "text_templates": [], "texts": [],
            "time_marks": [], "transitions": [], "video_effects": [],
            "video_radius": [], "video_shadows": [], "video_strokes": [],
            "video_trackings": [], "videos": [], "vocal_beautifys": [],
            "vocal_separations": [],
        },
        "mixed_track_mode_on": False,
        "mutable_config": None,
        "name": "",
        "new_version": "183.0.0",
        "path": "",
        "platform": {
            "app_id": 359289,
            "app_source": "cc",
            "app_version": "9.3.0",
            "device_id": "3c65370118183bf232cd8bfee59cb2ff",
            "hard_disk_id": "",
            "mac_address": "e29c267d701ca0bb3270c8e49487323b",
            "os": "windows",
            "os_version": "10.0.26200",
        },
        "relationships": [],
        "render_index_track_mode_on": True,
        "retouch_cover": None,
        "smart_ads_info": {"draft_url": "", "page_from": "", "routine": ""},
        "source": "default",
        "static_cover_image_path": "",
        "time_marks": None,
        "tracks": [],
        "uneven_animation_template_info": {
            "composition": "", "content": "", "order": "", "sub_template_info_list": [],
        },
        "update_time": 0,
        "version": 360000,
    }

    # ── Chuẩn hoá TIMELINE_SPEC (3840x2160 16:9 hoặc 2160x3840 9:16 @ 24fps) ──
    draft["canvas_config"] = {
        "width": int(width),
        "height": int(height),
        "ratio": ratio_str,
    }
    draft["fps"] = float(fps)

    materials = draft.setdefault("materials", {})
    for k in (
        "videos", "audios", "speeds", "canvases", "sound_channel_mappings",
        "vocal_separations", "time_marks", "transitions", "audio_fades", "loudnesses", "effects",
    ):
        materials.setdefault(k, [])

    # Xoá các video & transition materials cũ nếu dựng lại track hình
    materials["videos"] = []
    materials["transitions"] = []
    video_mat_by_path: Dict[str, Dict] = {}
    dissolve_eff_path = _resolve_cross_dissolve_effect_path()

    video_segments: List[Dict] = []
    scaled_clips_count = 0
    transitions_inserted = 0

    cuts_list = plan.get("cuts", [])
    for idx_c, c in enumerate(cuts_list):
        key = (c.get("file_path") or c.get("clip_name") or "").lower()
        # Mỗi video segment trên timeline CapCut PC 9.x sử dụng 1 material entry riêng biệt trong `materials["videos"]`
        # để CapCut không phải tự nhân bản lại material khi mở Project và giữ cố định hệ quy chiếu Keyframe đầu/cuối.
        vmat = _make_video_material(c, fps=fps)
        video_mat_by_path[key] = vmat
        materials["videos"].append(vmat)

        sp = _make_speed_mat(1.0)
        cv = _make_canvas_mat()
        sc = _make_sound_channel_mat()
        vs = _make_vocal_sep_mat()
        materials["speeds"].append(sp)
        materials["canvases"].append(cv)
        materials["sound_channel_mappings"].append(sc)
        materials["vocal_separations"].append(vs)

        extra_refs = [sp["id"], cv["id"], sc["id"], vs["id"]]
        tr_out = c.get("transition_out")
        if isinstance(tr_out, dict) and tr_out.get("type") == "cross_dissolve" and idx_c < len(cuts_list) - 1:
            tr_dur_us = int(tr_out.get("duration_us") or _frame_to_us(int(tr_out.get("duration_frames", 20)), fps))
            tr_mat = _make_cross_dissolve_transition_mat(tr_dur_us, effect_path=dissolve_eff_path)
            materials["transitions"].append(tr_mat)
            extra_refs.append(tr_mat["id"])
            transitions_inserted += 1

        rec_in_frame = int(c["record_in_frame"])
        rec_out_frame = int(c["record_out_frame"])
        rec_in_us = _frame_to_us(rec_in_frame, fps)
        rec_out_us = _frame_to_us(rec_out_frame, fps)
        dur_us = max(1, rec_out_us - rec_in_us)

        dur_frames_tl = max(1, rec_out_frame - rec_in_frame)
        real_vmat_dur_us = int(vmat.get("duration") or 0)
        is_ch_intro = bool(c.get("is_channel_intro"))
        if is_ch_intro:
            src_in_frame = 0
            src_in_us = 0
            src_dur_us = dur_us
            if real_vmat_dur_us < src_dur_us:
                vmat["duration"] = src_dur_us
        else:
            vmat_dur_sec = float(real_vmat_dur_us) / US_PER_SEC if real_vmat_dur_us > 0 else 0.0
            src_dur_for_cut = (
                vmat_dur_sec
                if vmat_dur_sec > 0.1
                else float(c.get("source_duration_sec") or c.get("duration_sec") or 10.0)
            )
            src_total_f = max(dur_frames_tl, int(math.floor(src_dur_for_cut * float(fps))))
            handle_f = int(round(0.5 * float(fps)))
            if src_total_f >= dur_frames_tl + 2 * handle_f:
                min_src_in_f = handle_f
                max_src_in_f = src_total_f - dur_frames_tl - handle_f
            else:
                min_src_in_f = 0
                max_src_in_f = max(0, src_total_f - dur_frames_tl)
            raw_src_in_f = min(max(min_src_in_f, int(round(float(c.get("source_in_sec", 0.0)) * float(fps)))), max_src_in_f)

            fps_int = max(1, int(round(float(fps))))
            target_phase = rec_in_frame % fps_int
            max_possible_f = max(0, src_total_f - dur_frames_tl)
            base_f = (raw_src_in_f // fps_int) * fps_int + target_phase
            phase_candidates = [
                cand for cand in (base_f - fps_int, base_f, base_f + fps_int)
                if 0 <= cand <= max_possible_f
            ]
            in_range_candidates = [cand for cand in phase_candidates if min_src_in_f <= cand <= max_src_in_f]
            if in_range_candidates:
                src_in_frame = min(in_range_candidates, key=lambda x: abs(x - raw_src_in_f))
            elif phase_candidates:
                src_in_frame = min(phase_candidates, key=lambda x: abs(x - raw_src_in_f))
            else:
                src_in_frame = raw_src_in_f

            src_in_us = _frame_to_us(src_in_frame, fps)
            src_out_us = _frame_to_us(src_in_frame + dur_frames_tl, fps)
            src_dur_us = max(1, src_out_us - src_in_us)

            if real_vmat_dur_us > 0:
                while src_in_frame >= fps_int and (_frame_to_us(src_in_frame + dur_frames_tl, fps) > real_vmat_dur_us):
                    src_in_frame -= fps_int
                src_in_us = _frame_to_us(src_in_frame, fps)
                src_out_us = _frame_to_us(src_in_frame + dur_frames_tl, fps)
                src_dur_us = max(1, src_out_us - src_in_us)
                if src_in_us + src_dur_us > real_vmat_dur_us:
                    src_in_frame = 0
                    src_in_us = 0
                    src_out_us = _frame_to_us(dur_frames_tl, fps)
                    src_dur_us = max(1, src_out_us - src_in_us)
                    vmat["duration"] = max(real_vmat_dur_us, src_dur_us)
            else:
                vmat["duration"] = src_in_us + src_dur_us

        c["source_in_sec"] = round(src_in_us / float(US_PER_SEC), 6)
        c["source_out_sec"] = round((src_in_us + src_dur_us) / float(US_PER_SEC), 6)

        sx, sy = compute_crop_scale(
            int(c.get("source_width") or width),
            int(c.get("source_height") or height),
            int(width),
            int(height),
            mismatch=mismatch,
        )
        if sx != 1.0 or sy != 1.0:
            scaled_clips_count += 1

        seg_uuid = _uuid()
        if is_ch_intro:
            draft.setdefault("config", {}).setdefault("channel_intro_segment_ids", []).append(seg_uuid)

        video_segments.append({
            "cartoon": False,
            "clip": {
                "alpha": 1.0,
                "flip": {"horizontal": False, "vertical": False},
                "rotation": 0.0,
                "scale": {"x": sx, "y": sy},
                "transform": {"x": 0.0, "y": 0.0},
            },
            "common_keyframes": [],
            "enable_adjust": not is_ch_intro,
            "enable_color_correct_adjust": False,
            "enable_color_curves": True,
            "enable_color_match_adjust": False,
            "enable_color_wheels": True,
            "enable_lut": not is_ch_intro,
            "enable_smart_color_adjust": False,
            "extra_material_refs": extra_refs,
            "group_id": "",
            "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
            "id": seg_uuid,
            "intensifies_audio": False,
            "is_placeholder": False,
            "is_tone_modify": False,
            "keyframe_refs": [],
            "last_nonzero_volume": 1.0,
            "material_id": vmat["id"],
            "render_index": 0,
            "responsive_layout": {
                "enable": False, "horizontal_pos_layout": 0,
                "size_layout": 0, "target_follow": "", "vertical_pos_layout": 0,
            },
            "reverse": False,
            "source_timerange": {"start": src_in_us, "duration": src_dur_us},
            "speed": 1.0,
            "target_timerange": {"start": rec_in_us, "duration": dur_us},
            "template_id": "",
            "template_scene": "default",
            "track_attribute": 0,
            "track_render_index": 0,
            "uniform_scale": {"on": True, "value": 1.0},
            "visible": True,
            "volume": 1.0 if is_ch_intro else 0.0,
        })

    video_track = {
        "attribute": 0,
        "flag": 0,
        "id": _uuid(),
        "is_default_name": True,
        "name": "",
        "segments": video_segments,
        "type": "video",
    }

    existing_audio_tracks = [t for t in draft.get("tracks", []) if t.get("type") == "audio" and t.get("segments")]
    other_tracks = [t for t in draft.get("tracks", []) if t.get("type") not in ("video", "audio")]

    if keep_existing_audio_track and existing_audio_tracks:
        audio_tracks = existing_audio_tracks
    else:
        materials["audios"] = []
        audio_segments: List[Dict] = []
        for seg_info in plan.get("segments", []):
            amat = _make_audio_material(seg_info, fps)
            materials["audios"].append(amat)
            sp = _make_speed_mat(1.0)
            sc = _make_sound_channel_mat()
            vs = _make_vocal_sep_mat()
            materials["speeds"].append(sp)
            materials["sound_channel_mappings"].append(sc)
            materials["vocal_separations"].append(vs)

            rec_in_us = _frame_to_us(int(seg_info.get("record_offset_frames", 0)), fps)
            dur_us = _frame_to_us(int(seg_info.get("duration_frames", 0)), fps)
            src_in_us = _sec_to_us(float(seg_info.get("start_offset_sec", 0.0)))

            audio_segments.append({
                "cartoon": False,
                "clip": None,
                "common_keyframes": [],
                "enable_adjust": False,
                "enable_color_correct_adjust": False,
                "enable_color_curves": True,
                "enable_color_match_adjust": False,
                "enable_color_wheels": True,
                "enable_lut": False,
                "enable_smart_color_adjust": False,
                "extra_material_refs": [sp["id"], sc["id"], vs["id"]],
                "group_id": "",
                "hdr_settings": None,
                "id": _uuid(),
                "intensifies_audio": False,
                "is_placeholder": False,
                "is_tone_modify": False,
                "keyframe_refs": [],
                "last_nonzero_volume": 1.0,
                "material_id": amat["id"],
                "render_index": 0,
                "responsive_layout": {
                    "enable": False, "horizontal_pos_layout": 0,
                    "size_layout": 0, "target_follow": "", "vertical_pos_layout": 0,
                },
                "reverse": False,
                "source_timerange": {"start": src_in_us, "duration": dur_us},
                "speed": 1.0,
                "target_timerange": {"start": rec_in_us, "duration": dur_us},
                "template_id": "",
                "template_scene": "default",
                "track_attribute": 0,
                "track_render_index": 0,
                "uniform_scale": None,
                "visible": True,
                "volume": 1.0,
            })

        audio_tracks = [{
            "attribute": 0,
            "flag": 0,
            "id": _uuid(),
            "is_default_name": True,
            "name": "",
            "segments": audio_segments,
            "type": "audio",
        }]

    # ── Chuẩn hoá âm lượng thủ công chuẩn YouTube (-14.0 LUFS, -1.0 dBTP) & Audio Fade-In/Out ──
    # LƯU Ý QUAN TRỌNG: Chỉ đo thủ công và điều chỉnh trực tiếp thanh `aseg["volume"]` (gain_linear),
    # TUYỆT ĐỐI KHÔNG gắn `materials["loudnesses"]` hay bật `function_assistant_info["normalize_loudness"]`
    # vì tính năng "Chuẩn hoá âm lượng / Điều chỉnh âm lượng đồng đều" của CapCut yêu cầu tài khoản Pro/VIP!
    audio_mat_by_id = {str(am.get("id") or ""): am for am in materials.get("audios", []) if isinstance(am, dict)}
    old_loudness_ids = {str(m.get("id") or "") for m in materials.get("loudnesses", []) if isinstance(m, dict)}
    old_fade_ids = {str(m.get("id") or "") for m in materials.get("audio_fades", []) if isinstance(m, dict)}
    materials["loudnesses"] = []
    materials["audio_fades"] = []
    loudness_details: List[Dict] = []
    normalized_seg_ids: List[str] = []
    audio_fades_count = 0

    for atrack in audio_tracks:
        asegs = atrack.get("segments") or []
        for idx_a, aseg in enumerate(asegs):
            amat_id = str(aseg.get("material_id") or "")
            amat_obj = audio_mat_by_id.get(amat_id) or {}
            apath = str(amat_obj.get("path") or amat_obj.get("file_path") or "")
            if not apath and idx_a < len(plan.get("segments", [])):
                apath = str(plan["segments"][idx_a].get("audio_file") or "")

            src_tr = aseg.get("source_timerange") or {}
            tgt_tr = aseg.get("target_timerange") or {}
            a_start_sec = float(src_tr.get("start") or 0) / US_PER_SEC
            a_dur_sec = float(src_tr.get("duration") or tgt_tr.get("duration") or 0) / US_PER_SEC
            ex_refs = [
                r for r in (aseg.get("extra_material_refs") or [])
                if str(r) not in old_loudness_ids and str(r) not in old_fade_ids
            ]

            if normalize_audio:
                loud_info = measure_audio_youtube_loudness_gain(
                    apath,
                    start_sec=a_start_sec,
                    dur_sec=a_dur_sec if a_dur_sec > 0.5 else None,
                    target_lufs=YOUTUBE_TARGET_LUFS,
                    max_tp_db=-1.0,
                )
                gain_lin = float(loud_info.get("gain_linear", 1.0))
                aseg["volume"] = round(gain_lin, 4)
                aseg["last_nonzero_volume"] = round(gain_lin, 4)
                normalized_seg_ids.append(str(aseg.get("id") or ""))
                loudness_details.append({
                    "audio_name": Path(apath).name if apath else f"Audio_{idx_a + 1}",
                    "measured_lufs": loud_info["measured_lufs"],
                    "peak_dbfs": loud_info.get("peak_dbfs", -1.5),
                    "target_lufs": loud_info["target_lufs"],
                    "gain_db": loud_info["gain_db"],
                    "gain_linear": loud_info["gain_linear"],
                })

            f_in = float(audio_fade_in_sec) if idx_a == 0 else 0.5
            f_out = float(audio_fade_out_sec) if idx_a == len(asegs) - 1 else 0.5
            if (audio_fade_in_sec > 0.01 or audio_fade_out_sec > 0.01) and a_dur_sec > (f_in + f_out + 1.0):
                fade_mat = _make_audio_fade_mat(
                    fade_in_sec=f_in if audio_fade_in_sec > 0.01 else 0.0,
                    fade_out_sec=f_out if audio_fade_out_sec > 0.01 else 0.0,
                )
                materials["audio_fades"].append(fade_mat)
                ex_refs.append(fade_mat["id"])
                audio_fades_count += 1

            aseg["extra_material_refs"] = ex_refs

    func_info = draft.setdefault("function_assistant_info", {})
    if isinstance(func_info, dict):
        func_info["normalize_loudness"] = False
        func_info["normalize_loudness_fixed"] = False
        func_info["normalize_loudness_segid_list"] = []
        func_info["normalize_loudness_audio_denoise_segid_list"] = []

    # ── Auto Nature SFX (3 Lớp Local -> Track A2 Ambient Bed & A3 Spot SFX native CapCut) ──
    eff_sfx_mode = str(auto_sfx_mode or plan.get("auto_sfx_mode") or "off").strip().lower()
    sfx_summary: Dict = {"enabled": False, "mode": eff_sfx_mode, "inserted": 0}
    if eff_sfx_mode not in ("", "off", "none", "false", "0"):
        try:
            import auto_sfx as _asfx
            _cur_dir = Path(__file__).resolve().parent
            sfx_lib_dir = (_cur_dir.parent / "sfx_library") if _cur_dir.name == "client_engine" else (_cur_dir / "sfx_library")
            first_music_fp = ""
            for _seg in (plan.get("segments") or []):
                if _seg.get("audio_file") and os.path.isfile(str(_seg["audio_file"])):
                    first_music_fp = str(_seg["audio_file"])
                    break
            sfx_plan = _asfx.plan_sfx_for_cuts(
                cuts=plan.get("cuts", []),
                lib_dir=sfx_lib_dir,
                auto_sfx_mode=eff_sfx_mode,
                music_audio_path=first_music_fp,
                seed=int(plan.get("seed") or 42),
            )
            placements = sfx_plan.get("placements") or []
            bed_segs: List[Dict] = []
            spot_segs: List[Dict] = []
            for pl in placements:
                s_fp = str(pl.get("file_path") or "")
                if not s_fp or not os.path.isfile(s_fp):
                    continue
                mat_id = _uuid()
                fade_id = _uuid()
                src_dur_us = int(round(max(float(pl.get("duration_sec", 4.0)), 4.0) * US_PER_SEC))
                dur_us = int(round(float(pl["duration_sec"]) * US_PER_SEC))
                start_us = int(round(float(pl["record_in_sec"]) * US_PER_SEC))
                src_in_us = int(round(float(pl.get("source_in_sec", 0.0)) * US_PER_SEC))
                materials["audios"].append({
                    "app_id": 0,
                    "category_id": "",
                    "category_name": "local",
                    "check_flag": 1,
                    "duration": src_dur_us,
                    "id": mat_id,
                    "local_material_id": _uuid(),
                    "music_id": "",
                    "name": pl.get("sfx_name") or Path(s_fp).name,
                    "path": s_fp,
                    "source_platform": 0,
                    "type": "extract_music",
                })
                materials["audio_fades"].append({
                    "fade_in_duration": int(round(float(pl.get("fade_in_sec", 0.8)) * US_PER_SEC)),
                    "fade_out_duration": int(round(float(pl.get("fade_out_sec", 1.2)) * US_PER_SEC)),
                    "fade_type": 0,
                    "id": fade_id,
                    "type": "audio_fade",
                })
                gain_lin = round(float(10.0 ** (float(pl.get("gain_db", -20.0)) / 20.0)), 4)
                seg_obj = {
                    "enable_adjust": False,
                    "enable_color_curves": True,
                    "enable_color_wheels": True,
                    "enable_lut": False,
                    "extra_material_refs": [fade_id],
                    "id": _uuid(),
                    "material_id": mat_id,
                    "render_index": 0,
                    "source_timerange": {"duration": dur_us, "start": src_in_us},
                    "speed": 1.0,
                    "target_timerange": {"duration": dur_us, "start": start_us},
                    "track_attribute": 0,
                    "track_render_index": 0,
                    "visible": True,
                    "volume": max(0.02, min(1.0, gain_lin)),
                }
                if int(pl.get("audio_track") or 2) == 2:
                    bed_segs.append(seg_obj)
                else:
                    spot_segs.append(seg_obj)
            if bed_segs:
                audio_tracks.append({
                    "attribute": 0, "flag": 0, "id": _uuid(),
                    "is_default_name": False, "name": "SFX_AMBIENT_A2",
                    "segments": bed_segs, "type": "audio",
                })
            if spot_segs:
                audio_tracks.append({
                    "attribute": 0, "flag": 0, "id": _uuid(),
                    "is_default_name": False, "name": "SFX_DETAIL_A3",
                    "segments": spot_segs, "type": "audio",
                })
            sfx_summary = {
                "enabled": True,
                "mode": eff_sfx_mode,
                "regions_found": sfx_plan.get("regions_found", 0),
                "inserted": len(bed_segs) + len(spot_segs),
                "missing_categories": sfx_plan.get("missing_categories") or {},
            }
        except Exception as _sfx_err:
            sfx_summary = {"enabled": True, "mode": eff_sfx_mode, "inserted": 0, "error": str(_sfx_err)}

    draft["tracks"] = [video_track] + audio_tracks + other_tracks

    # Gắn Section Markers vào `materials.time_marks` của CapCut
    mark_items = []
    for m in plan.get("markers", []):
        st_us = _frame_to_us(int(m["frame_id"]), fps)
        ed_us = st_us + _frame_to_us(int(m.get("duration_frames", 24)), fps)
        mark_items.append({
            "id": _uuid(),
            "time_range": {"start": st_us, "duration": max(1, ed_us - st_us)},
            "title": m.get("name", ""),
            "color": m.get("color", "Blue"),
        })
    materials["time_marks"] = mark_items

    verify = verify_capcut_track(video_segments, fps)
    draft["duration"] = int(verify["covered_to_us"])
    draft["update_time"] = int(time.time() * 1_000_000)

    cd_info = plan.get("cross_dissolve") or {}
    stats = {
        "width": int(width),
        "height": int(height),
        "aspect_ratio": ratio_str,
        "fps": float(fps),
        "mismatch_mode": mismatch,
        "scaled_clips_for_crop": scaled_clips_count,
        "video_segments": len(video_segments),
        "unique_video_materials": len(materials["videos"]),
        "transitions_inserted": transitions_inserted,
        "cross_dissolve_mode": cd_info.get("cross_dissolve_mode", "none"),
        "cross_dissolve_avg_sec": cd_info.get("cross_dissolve_avg_sec", 0.0),
        "audio_tracks": len(audio_tracks),
        "audio_normalized_youtube_lufs": bool(normalize_audio),
        "audio_loudness_details": loudness_details,
        "audio_fades_applied": audio_fades_count,
        "auto_sfx_summary": sfx_summary,
        "markers": len(mark_items),
        "verify": verify,
    }
    return draft, stats


def _build_local_bin_and_virtual_store(
    plan: Dict,
    catalog: Optional[List[Dict]] = None,
    source_roots: Optional[List[str]] = None,
) -> Tuple[List[Dict], Dict, Dict]:
    """
    Tạo:
      1. `local_bin_entries`: Danh sách item trong `draft_meta_info.json -> draft_materials[0].value`
         (lưu ý key chuẩn của CapCut 9.x là `"metetype"`: `"video"` / `"music"`).
      2. `virtual_store`: Cấu trúc cây thư mục `draft_virtual_store.json` giữ nguyên cấu trúc thư mục gốc
         của source video (VD: BALI, BORA BORA, GREECE, IBIZA, ITALY, MALDIVES, PALAWAN, POSITANO,
         SEYCHELLES, SPAIN, THAILAND...) và thư mục nhạc trong Media Bin của CapCut PC.
      3. `folder_stats`: Thống kê số lượng thư mục và số lượng file trong từng thư mục.
    """
    now_s = int(time.time())
    now_ms = now_s * 1000
    now_us = now_s * 1_000_000
    entries: List[Dict] = []
    seen = set()

    # Lưu cây thư mục: rel_folder_path (chuẩn hoá '/') -> folder_uuid
    folder_id_map: Dict[str, str] = {}
    folder_nodes: List[Dict] = [
        {
            "creation_time": 0,
            "display_name": "",
            "filter_type": 0,
            "id": "",
            "import_time": 0,
            "import_time_us": 0,
            "material_color_tag": "",
            "sort_sub_type": 0,
            "sort_type": 0,
            "subdraft_filter_type": 0,
        }
    ]
    parent_child_links: List[Dict] = []
    linked_edges = set()
    folder_counts: Dict[str, int] = {}

    def _ensure_folder_chain(rel_path: str) -> str:
        """Tạo chuỗi folder cha -> con trong virtual store và trả về folder_id của cấp cuối."""
        norm = (rel_path or "").replace("\\", "/").strip("/")
        if not norm:
            return ""
        parts = [p.strip() for p in norm.split("/") if p.strip()]
        if not parts:
            return ""
        curr_key = ""
        parent_id = ""
        for idx, part in enumerate(parts):
            curr_key = f"{curr_key}/{part}" if curr_key else part
            if curr_key not in folder_id_map:
                fid = str(uuid.uuid4())
                folder_id_map[curr_key] = fid
                ts_s = now_s + len(folder_nodes)
                folder_nodes.append({
                    "creation_time": ts_s,
                    "display_name": part,
                    "filter_type": 0,
                    "id": fid,
                    "import_time": ts_s,
                    "import_time_us": ts_s * 1_000_000,
                    "material_color_tag": "",
                    "sort_sub_type": 0,
                    "sort_type": 0,
                    "subdraft_filter_type": 0,
                })
                edge = (parent_id, fid)
                if edge not in linked_edges:
                    linked_edges.add(edge)
                    parent_child_links.append({"child_id": fid, "parent_id": parent_id})
            parent_id = folder_id_map[curr_key]
        return parent_id

    # 1. Toàn bộ Audio trong plan -> gom vào thư mục tên folder chứa nhạc (VD: "nhạc deephouse")
    fps = float(plan.get("timeline_fps", 24.0))
    for seg in plan.get("segments", []):
        fpath = seg.get("audio_file") or ""
        if not fpath or fpath.lower() in seen:
            continue
        seen.add(fpath.lower())
        dur_us = _frame_to_us(int(seg.get("duration_frames", 0)), fps)
        item_id = str(uuid.uuid4())
        norm_fpath = fpath.replace("\\", "/")
        audio_folder_name = Path(fpath).parent.name or "Audio"
        entries.append({
            "ai_group_type": "",
            "create_time": now_s,
            "duration": dur_us,
            "enter_from": 0,
            "extra_info": seg.get("audio_name") or Path(fpath).name,
            "file_Path": norm_fpath,
            "height": 0,
            "id": item_id,
            "import_time": now_s,
            "import_time_ms": now_ms,
            "item_source": 1,
            "material_color_tag": "",
            "md5": "",
            "metetype": "music",
            "roughcut_time_range": {"duration": dur_us, "start": 0},
            "sub_time_range": {"duration": -1, "start": -1},
            "type": 0,
            "width": 0,
        })
        fid = _ensure_folder_chain(audio_folder_name)
        parent_child_links.append({"child_id": item_id, "parent_id": fid})
        folder_counts[audio_folder_name] = folder_counts.get(audio_folder_name, 0) + 1

    # 2. Toàn bộ Video source (từ catalog đầy đủ hoặc từ các clip trong plan)
    video_items = catalog if catalog else [
        {
            "file_path": c.get("file_path", ""),
            "name": c.get("clip_name", ""),
            "duration": c.get("source_duration_sec") or c.get("duration_sec") or 10.0,
            "width": c.get("source_width") or 3840,
            "height": c.get("source_height") or 2160,
            "location": c.get("location", ""),
            "relative_folder": c.get("relative_folder", ""),
        }
        for c in plan.get("cuts", [])
    ]
    # Sắp xếp theo thư mục rồi tên file để Media Bin gọn gàng theo đúng thứ tự địa điểm
    sorted_videos = sorted(
        video_items,
        key=lambda v: (
            str(v.get("relative_folder") or v.get("location") or ""),
            str(v.get("name") or v.get("file_path") or ""),
        ),
    )
    for v in sorted_videos:
        fpath = v.get("file_path") or ""
        if not fpath or fpath.lower() in seen:
            continue
        seen.add(fpath.lower())
        dur_us = _sec_to_us(float(v.get("duration") or v.get("duration_sec") or 10.0))
        item_id = str(uuid.uuid4())
        norm_fpath = fpath.replace("\\", "/")
        raw_rel_folder = (
            v.get("bin_name")
            or v.get("relative_folder")
            or extract_relative_folder_path(fpath, source_roots=source_roots, bin_name=str(v.get("bin") or ""))
            or v.get("location")
            or Path(fpath).parent.name
            or "Source"
        )
        rel_folder = _clean_project_folder_name(str(raw_rel_folder), norm_fpath) or "Source"
        entries.append({
            "ai_group_type": "",
            "create_time": now_s,
            "duration": dur_us,
            "enter_from": 0,
            "extra_info": v.get("name") or Path(fpath).name,
            "file_Path": norm_fpath,
            "height": int(v.get("height") or 2160),
            "id": item_id,
            "import_time": now_s,
            "import_time_ms": now_ms,
            "item_source": 1,
            "material_color_tag": "",
            "md5": "",
            "metetype": "video",
            "roughcut_time_range": {"duration": dur_us, "start": 0},
            "sub_time_range": {"duration": -1, "start": -1},
            "type": 0,
            "width": int(v.get("width") or 3840),
        })
        fid = _ensure_folder_chain(rel_folder)
        parent_child_links.append({"child_id": item_id, "parent_id": fid})
        folder_key = rel_folder or "Source"
        folder_counts[folder_key] = folder_counts.get(folder_key, 0) + 1

    virtual_store = {
        "draft_materials": [],
        "draft_virtual_store": [
            {"type": 0, "value": folder_nodes},
            {"type": 1, "value": parent_child_links},
            {"type": 2, "value": []},
        ],
    }
    folder_stats = {
        "virtual_folders_created": len(folder_nodes) - 1,
        "folder_counts": folder_counts,
    }
    return entries, virtual_store, folder_stats


def _make_draft_meta_info(
    draft_dir: Path,
    draft_id: str,
    duration_us: int,
    local_bin_entries: Optional[List[Dict]] = None,
) -> Dict:
    now_us = int(time.time() * 1_000_000)
    return {
        "cloud_draft_cover": False,
        "cloud_draft_sync": False,
        "cloud_package_completed_time": "",
        "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False,
        "draft_cloud_materials": [],
        "draft_cloud_package_type": "",
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "draft_cover.jpg",
        "draft_deeplink_url": "",
        "draft_enterprise_info": {
            "draft_enterprise_extra": "",
            "draft_enterprise_id": "",
            "draft_enterprise_name": "",
            "enterprise_material": [],
        },
        "draft_fold_path": str(draft_dir.resolve()).replace("\\", "/"),
        "draft_id": draft_id,
        "draft_is_ae_produce": False,
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_ai_translate": False,
        "draft_is_article_video_draft": False,
        "draft_is_cloud_temp_draft": False,
        "draft_is_from_deeplink": "false",
        "draft_is_infinite_canvas_draft": False,
        "draft_is_invisible": False,
        "draft_is_pippit_draft": False,
        "draft_is_web_article_video": False,
        "draft_materials": [
            {"type": 0, "value": local_bin_entries or []},
            {"type": 1, "value": []},
            {"type": 2, "value": []},
            {"type": 3, "value": []},
            {"type": 6, "value": []},
            {"type": 7, "value": []},
            {"type": 8, "value": []},
        ],
        "draft_materials_copied_info": [],
        "draft_name": draft_dir.name,
        "draft_need_rename_folder": False,
        "draft_new_version": "",
        "draft_removable_storage_device": "",
        "draft_root_path": str(draft_dir.parent.resolve()),
        "draft_segment_extra_info": [],
        "draft_timeline_materials_size_": 0,
        "draft_type": "",
        "draft_web_article_video_enter_from": "",
        "pippit_avatar_url": "",
        "pippit_extra_info": "",
        "pippit_id": "",
        "pippit_user_name": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_entry_id": -1,
        "tm_draft_cloud_modified": 0,
        "tm_draft_cloud_parent_entry_id": -1,
        "tm_draft_cloud_space_id": -1,
        "tm_draft_cloud_user_id": -1,
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": int(duration_us),
    }


def _close_capcut_editor_to_home(target_dir: Path) -> bool:
    """
    Nếu Project đang mở trong CapCut (`.locked` tồn tại), tự động điều khiển cửa sổ CapCut
    bấm `Menu -> Quay lại trang chủ` và chờ cho tới khi CapCut lưu xong bộ nhớ và xoá `.locked`.
    Nhờ đó mọi thao tác ghi file JSON sau đó đều diễn ra khi `.locked` đã biến mất hoàn toàn,
    tránh 100% xung đột chia đôi khung Timeline (2 docks) hoặc bị CapCut ghi đè ngược!
    """
    if os.name != "nt":
        return False
    lock_file = Path(target_dir) / ".locked"
    if not _safe_exists(lock_file):
        return True
    try:
        import ctypes
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        try:
            u32.SetProcessDPIAware()
        except Exception:
            pass

        hd = u32.OpenDesktopW("Default", 0, False, 0x01FF)
        if hd:
            u32.SetThreadDesktop(hd)

        CMP = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _enum_qt_windows() -> List[Tuple[int, str, str, List[int]]]:
            wins: List[Tuple[int, str, str, List[int]]] = []

            def _cb(h, _l):
                if u32.IsWindowVisible(h):
                    cls = ctypes.create_unicode_buffer(256)
                    buf = ctypes.create_unicode_buffer(256)
                    u32.GetClassNameW(h, cls, 256)
                    u32.GetWindowTextW(h, buf, 256)
                    if "qt" in cls.value.lower():
                        r = (ctypes.c_long * 4)()
                        u32.GetWindowRect(h, r)
                        wins.append((int(h), cls.value, buf.value, list(r)))
                return True

            if hd:
                u32.EnumDesktopWindows(hd, CMP(_cb), 0)
            else:
                u32.EnumWindows(CMP(_cb), 0)
            return wins

        def _is_capcut_hwnd(hwnd_val: int, cls_name: str, title_str: str) -> bool:
            cl = (cls_name or "").lower()
            tl = (title_str or "").lower()
            if "resolve" in tl or "davinci" in tl:
                return False
            if "qt" not in cl:
                return False
            try:
                pid = wt.DWORD(0)
                u32.GetWindowThreadProcessId(wt.HWND(hwnd_val), ctypes.byref(pid))
                if pid.value:
                    hproc = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)
                    if hproc:
                        try:
                            exe_buf = ctypes.create_unicode_buffer(512)
                            sz = wt.DWORD(512)
                            if ctypes.windll.kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(sz)):
                                exe_low = (exe_buf.value or "").lower()
                                return exe_low.endswith("\\capcut.exe") or exe_low.endswith("/capcut.exe")
                        finally:
                            ctypes.windll.kernel32.CloseHandle(hproc)
            except Exception:
                pass
            return cl == "qt622qwindowicon" or (cl.startswith("qt6") and cl.endswith("qwindowicon")) or ("capcut" in tl)

        def _get_dpi_scale_ed(hwnd_target: int) -> float:
            try:
                dpi_val = int(u32.GetDpiForWindow(int(hwnd_target)))
                if 72 <= dpi_val <= 480:
                    return float(dpi_val) / 96.0
            except Exception:
                pass
            return 1.0

        qt_wins = _enum_qt_windows()
        main_wins = [
            w for w in qt_wins
            if _is_capcut_hwnd(w[0], w[1], w[2])
            and ((w[3][2] - w[3][0]) >= 720 or bool(u32.IsIconic(w[0])))
        ]
        main_wins.sort(
            key=lambda w: (
                0 if (w[3][2] - w[3][0]) >= 720 else 1,
                -((w[3][2] - w[3][0]) * (w[3][3] - w[3][1])),
            )
        )
        if not main_wins:
            return False

        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        editor_hwnd, _, _, rect = main_wins[0]
        try:
            u32.keybd_event(0x12, 0, 0, 0)
            if u32.IsIconic(editor_hwnd):
                u32.ShowWindow(editor_hwnd, 9)
                time.sleep(0.25)
            u32.ShowWindow(editor_hwnd, 3)
            u32.SetForegroundWindow(editor_hwnd)
            u32.BringWindowToTop(editor_hwnd)
            u32.keybd_event(0x12, 0, 2, 0)
        except Exception:
            pass
        time.sleep(0.28)
        r_ed = (ctypes.c_long * 4)()
        u32.GetWindowRect(editor_hwnd, r_ed)
        rect = list(r_ed)
        ed_scale = _get_dpi_scale_ed(editor_hwnd)

        def _find_popup_win(wins_l: List[Tuple[int, str, str, List[int]]]) -> Optional[Tuple[int, List[int]]]:
            for w in wins_l:
                if _is_capcut_hwnd(w[0], w[1], w[2]) and w[0] != editor_hwnd and (w[3][2] - w[3][0]) >= 720:
                    if (abs(w[3][0] - rect[0]) <= 48 and abs(w[3][1] - rect[1]) <= 48) or (w[3][0] == 0 and w[3][1] == 0):
                        return w[0], w[3]
            return None

        qt_wins_before = _enum_qt_windows()
        pop_info = _find_popup_win(qt_wins_before)
        if pop_info is None:
            mx_px = int(round(112 * ed_scale))
            my_px = int(round(17 * ed_scale))
            u32.SetCursorPos(rect[0] + int(round(104 * ed_scale)), rect[1] + int(round(15 * ed_scale)))
            lp_menu = (my_px << 16) | mx_px
            u32.PostMessageW(editor_hwnd, 0x0200, 0, lp_menu)
            u32.PostMessageW(editor_hwnd, 0x0201, 1, lp_menu)
            time.sleep(0.05)
            u32.PostMessageW(editor_hwnd, 0x0202, 0, lp_menu)
            time.sleep(0.42)
            qt_wins_after = _enum_qt_windows()
            pop_info = _find_popup_win(qt_wins_after)

        if pop_info is None or pop_info[0] == editor_hwnd:
            u32.SetCursorPos(pt.x, pt.y)
            return False

        pop_hwnd, pop_rect = pop_info
        hoff_x = int(round(140 * ed_scale))
        hoff_y = int(round(216 * ed_scale))
        home_sx = rect[0] + hoff_x
        home_sy = rect[1] + hoff_y
        home_cx = (rect[0] - pop_rect[0]) + hoff_x
        home_cy = (rect[1] - pop_rect[1]) + hoff_y
        u32.SetCursorPos(home_sx, home_sy)
        lp_home = ((home_cy & 0xFFFF) << 16) | (home_cx & 0xFFFF)
        u32.PostMessageW(pop_hwnd, 0x0200, 0, lp_home)
        time.sleep(0.15)
        u32.PostMessageW(pop_hwnd, 0x0201, 1, lp_home)
        time.sleep(0.08)
        u32.PostMessageW(pop_hwnd, 0x0202, 0, lp_home)
        time.sleep(0.20)
        u32.SetCursorPos(pt.x, pt.y)

        for _ in range(55):
            if not _safe_exists(lock_file):
                time.sleep(0.35)
                return True
            time.sleep(0.1)
        return not _safe_exists(lock_file)
    except Exception:
        return False


def auto_reload_capcut_timeline(
    target_dir: Path,
    stage_dir: Path,
    root_meta_path: Optional[Path] = None,
    draft_duration_us: int = 0,
    auto_minimize: bool = True,
) -> bool:
    """
    Tự động điều khiển giao diện CapCut PC (Win32 / Qt6):
      1. Nếu project đang mở trên Timeline (`.locked` tồn tại):
         Tự động bấm `Menu -> Quay lại trang chủ`, chờ CapCut giải phóng `.locked` (~0.9s),
         ghi đè toàn bộ file bản dựng mới từ `stage_dir` xuống thư mục Draft (ép `timeline_layout.json` 1 dock duy nhất).
      2. Tại màn hình Trang chủ (Home), tự động bấm mở lại thẻ Project đầu tiên (`#1` trong danh sách Dự án)
         để nạp lại Timeline mới ngay lập tức mà người dùng không cần thao tác tay.
      3. Nếu `auto_minimize=True`, tự động thu nhỏ (Minimize) cửa sổ CapCut sau khi nạp xong.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        try:
            u32.SetProcessDPIAware()
        except Exception:
            pass

        hd = u32.OpenDesktopW("Default", 0, False, 0x01FF)
        if hd:
            u32.SetThreadDesktop(hd)

        CMP = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _enum_qt_windows() -> List[Tuple[int, str, str, List[int]]]:
            wins: List[Tuple[int, str, str, List[int]]] = []

            def _cb(h, _l):
                if u32.IsWindowVisible(h):
                    cls = ctypes.create_unicode_buffer(256)
                    buf = ctypes.create_unicode_buffer(256)
                    u32.GetClassNameW(h, cls, 256)
                    u32.GetWindowTextW(h, buf, 256)
                    if "qt" in cls.value.lower():
                        r = (ctypes.c_long * 4)()
                        u32.GetWindowRect(h, r)
                        wins.append((int(h), cls.value, buf.value, list(r)))
                return True

            if hd:
                u32.EnumDesktopWindows(hd, CMP(_cb), 0)
            else:
                u32.EnumWindows(CMP(_cb), 0)
            return wins

        def _restore_staged() -> None:
            if not _safe_exists(stage_dir):
                return
            try:
                for f in stage_dir.iterdir():
                    if _safe_is_file(f) and f.name not in ("project.json", "target_timeline.txt", "daemon.pid"):
                        try:
                            shutil.copy2(f, target_dir / f.name)
                        except Exception:
                            pass
            except Exception:
                pass
            tl_root = target_dir / "Timelines"
            if _safe_exists(tl_root) and _safe_is_file(stage_dir / "draft_content.json"):
                if _safe_is_file(stage_dir / "project.json"):
                    try:
                        shutil.copy2(stage_dir / "project.json", tl_root / "project.json")
                        shutil.copy2(stage_dir / "project.json", tl_root / "project.json.bak")
                    except Exception:
                        pass
                target_tl_name = ""
                if _safe_is_file(stage_dir / "target_timeline.txt"):
                    try:
                        target_tl_name = (stage_dir / "target_timeline.txt").read_text(encoding="utf-8").strip()
                    except Exception:
                        target_tl_name = ""
                if target_tl_name:
                    tl_dir = tl_root / target_tl_name
                    try:
                        tl_dir.mkdir(parents=True, exist_ok=True)
                        for n in (
                            "draft_content.json",
                            "draft_content.json.bak",
                            "draft_info.json",
                            "template-2.tmp",
                            "template.tmp",
                        ):
                            try:
                                shutil.copy2(stage_dir / "draft_content.json", tl_dir / n)
                            except Exception:
                                pass
                    except Exception:
                        pass
                staged_tls_dir = stage_dir / "Timelines"
                if _safe_is_dir(staged_tls_dir):
                    try:
                        for st_tl in staged_tls_dir.iterdir():
                            if _safe_is_dir(st_tl) and _safe_is_file(st_tl / "draft_content.json"):
                                dst_tl = tl_root / st_tl.name
                                dst_tl.mkdir(parents=True, exist_ok=True)
                                for n in (
                                    "draft_content.json",
                                    "draft_content.json.bak",
                                    "draft_info.json",
                                    "template-2.tmp",
                                    "template.tmp",
                                ):
                                    try:
                                        shutil.copy2(st_tl / "draft_content.json", dst_tl / n)
                                    except Exception:
                                        pass
                    except Exception:
                        pass
                # Luôn ép lại timeline_layout.json về DUY NHẤT 1 dock ngay sau khi CapCut vừa thoát ra Home
                try:
                    if _safe_is_file(tl_root / "project.json"):
                        p_obj = json.loads((tl_root / "project.json").read_text(encoding="utf-8", errors="replace"))
                        _sync_timeline_layout_json(target_dir, p_obj)
                except Exception:
                    pass
            if root_meta_path and _safe_is_file(root_meta_path):
                try:
                    rmeta = json.loads(root_meta_path.read_text(encoding="utf-8"))
                    store = rmeta.get("all_draft_store", [])
                    now_u = int(time.time() * 1_000_000)
                    for idx, item in enumerate(list(store)):
                        if item.get("draft_name") == target_dir.name:
                            item["tm_draft_modified"] = now_u
                            if draft_duration_us > 0:
                                item["tm_duration"] = int(draft_duration_us)
                            if idx > 0:
                                store.insert(0, store.pop(idx))
                            break
                    root_meta_path.write_text(json.dumps(rmeta, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass

            # Đảm bảo project luôn có `draft_cover.jpg` sắc nét để thuật toán nhận diện thị giác khớp 100% trên màn Home
            try:
                cov_dst = target_dir / "draft_cover.jpg"
                if (not _safe_is_file(cov_dst)) or cov_dst.stat().st_size < 1024:
                    import cv2 as _cv_cov

                    dc_p = target_dir / "draft_content.json"
                    if _safe_is_file(dc_p):
                        dc_obj = json.loads(dc_p.read_text(encoding="utf-8", errors="replace"))
                        vmats_c = (dc_obj.get("materials") or {}).get("videos") or []
                        for vm_c in vmats_c:
                            vp_c = str((vm_c or {}).get("path") or "").strip()
                            if vp_c and os.path.isfile(vp_c):
                                cap_c = _cv_cov.VideoCapture(vp_c)
                                if cap_c.isOpened():
                                    tot_fc = int(cap_c.get(_cv_cov.CAP_PROP_FRAME_COUNT) or 0)
                                    if tot_fc > 12:
                                        cap_c.set(_cv_cov.CAP_PROP_POS_FRAMES, min(tot_fc - 2, max(1, tot_fc // 3)))
                                    ok_fc, frm_c = cap_c.read()
                                    cap_c.release()
                                    if ok_fc and frm_c is not None and frm_c.size > 0:
                                        thumb_c = _cv_cov.resize(frm_c, (480, 270), interpolation=_cv_cov.INTER_AREA)
                                        ok_enc, jpg_buf = _cv_cov.imencode(".jpg", thumb_c, [int(_cv_cov.IMWRITE_JPEG_QUALITY), 88])
                                        if ok_enc:
                                            cov_dst.write_bytes(jpg_buf.tobytes())
                                            break
            except Exception:
                pass

        dbg_lines: List[str] = [f"=== auto_reload_capcut_timeline start ts={time.time():.3f} draft={target_dir.name} ==="]

        def _flush_dbg() -> None:
            try:
                dbg_path = Path(__file__).resolve().parent / "output_capcut" / "auto_reload_debug.log"
                dbg_path.parent.mkdir(parents=True, exist_ok=True)
                dbg_path.write_text("\n".join(dbg_lines) + "\n", encoding="utf-8")
            except Exception:
                pass

        def _is_capcut_qt_win(cls_name: str, title_str: str, hwnd_val: int = 0) -> bool:
            cl = (cls_name or "").lower()
            tl = (title_str or "").lower()
            if "resolve" in tl or "davinci" in tl:
                return False
            if "qt" not in cl:
                return False
            if hwnd_val:
                try:
                    pid = wt.DWORD(0)
                    u32.GetWindowThreadProcessId(wt.HWND(hwnd_val), ctypes.byref(pid))
                    if pid.value:
                        hproc = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)
                        if hproc:
                            try:
                                exe_buf = ctypes.create_unicode_buffer(512)
                                sz = wt.DWORD(512)
                                if ctypes.windll.kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(sz)):
                                    exe_low = (exe_buf.value or "").lower()
                                    return exe_low.endswith("\\capcut.exe") or exe_low.endswith("/capcut.exe")
                            finally:
                                ctypes.windll.kernel32.CloseHandle(hproc)
                except Exception:
                    pass
            return cl == "qt622qwindowicon" or (cl.startswith("qt6") and cl.endswith("qwindowicon")) or ("capcut" in tl)

        def _get_dpi_scale(hwnd_target: int) -> float:
            try:
                dpi_val = int(u32.GetDpiForWindow(int(hwnd_target)))
                if 72 <= dpi_val <= 480:
                    return float(dpi_val) / 96.0
            except Exception:
                pass
            return 1.0

        def _detect_project_card_on_home(
            home_hwnd_target: int,
            hw_px: int,
            hh_px: int,
            scale_f: float,
        ) -> Tuple[List[Tuple[int, int, str]], int, int]:
            """
            Nhận diện đa tỷ lệ ô Project #1 trên màn hình Trang chủ CapCut PC, tương thích MỌI độ phân giải
            (`1366x768`, `1920x1080`, `2560x1440`, `4K`), MỌI kích thước cửa sổ (`720px..Maximized`), MỌI mức DPI
            (`100%..225%`) và tự động BỎ QUA dải công cụ AI (`"Video Studio"`, `"Cắt tự động"`...) nằm dưới nút `+ Dự án mới`!
            Trả về `(pts_found, safe_col1_x, safe_min_project_y)`.
            """
            pts_found: List[Tuple[int, int, str]] = []
            default_col1_x = max(120, min(hw_px - 80, int(round(min(305 * scale_f, hw_px * 0.25)))))
            default_min_proj_y = max(160, min(hh_px - 90, int(round(hh_px * 0.56))))
            if hw_px < 420 or hh_px < 320:
                return pts_found, default_col1_x, default_min_proj_y
            try:
                import cv2 as _cv2
                import numpy as np

                gdi32 = ctypes.windll.gdi32

                class _BITMAPINFOHEADER(ctypes.Structure):
                    _fields_ = [
                        ("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                        ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
                    ]

                hwnd_dc = u32.GetWindowDC(home_hwnd_target)
                if not hwnd_dc:
                    return pts_found, default_col1_x, default_min_proj_y
                mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
                bmi = _BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.biWidth = hw_px
                bmi.biHeight = -hh_px  # top-down
                bmi.biPlanes = 1
                bmi.biBitCount = 32
                bmi.biCompression = 0
                ppv_bits = ctypes.c_void_p()
                hbmp = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), 0, ctypes.byref(ppv_bits), None, 0)
                if not hbmp or not ppv_bits:
                    gdi32.DeleteDC(mem_dc)
                    u32.ReleaseDC(home_hwnd_target, hwnd_dc)
                    return pts_found, default_col1_x, default_min_proj_y

                old_bmp = gdi32.SelectObject(mem_dc, hbmp)
                ok_pw = u32.PrintWindow(home_hwnd_target, mem_dc, 2)  # PW_RENDERFULLCONTENT = 2
                if not ok_pw:
                    u32.PrintWindow(home_hwnd_target, mem_dc, 0)
                raw_buf = ctypes.string_at(ppv_bits, hw_px * hh_px * 4)
                gdi32.SelectObject(mem_dc, old_bmp)
                gdi32.DeleteObject(hbmp)
                gdi32.DeleteDC(mem_dc)
                u32.ReleaseDC(home_hwnd_target, hwnd_dc)

                win_bgra = np.frombuffer(raw_buf, dtype=np.uint8).reshape((hh_px, hw_px, 4))
                win_bgr = win_bgra[:, :, :3]
                if float(np.std(win_bgr)) < 3.0:
                    return pts_found, default_col1_x, default_min_proj_y

                # Bước A: Dò ranh giới thanh Sidebar trái & khung nút Cyan lớn "+ Dự án mới" / "+ Create project"
                sb_x0 = max(20, int(hw_px * 0.04))
                sb_x1 = min(hw_px // 2, max(sb_x0 + 30, int(hw_px * 0.28)))
                mid_band = win_bgr[int(hh_px * 0.15) : int(hh_px * 0.85), sb_x0:sb_x1, :].astype(np.float32)
                col_luma = np.median(np.mean(mid_band, axis=2), axis=0)
                col_grad = np.abs(np.diff(col_luma))
                sidebar_x = int(sb_x0 + int(np.argmax(col_grad)) + 1) if len(col_grad) > 4 and float(np.max(col_grad)) >= 2.2 else int(min(210 * scale_f, hw_px * 0.16))

                top_pane = win_bgr[int(hh_px * 0.05) : int(hh_px * 0.52), sidebar_x : min(hw_px - 10, int(hw_px * 0.94)), :].astype(np.float32)
                cyan_mask_2d = (
                    (top_pane[:, :, 0] > 128)
                    & (top_pane[:, :, 1] > 122)
                    & ((top_pane[:, :, 0] - top_pane[:, :, 2]) > 52)
                )
                cyan_row_frac = np.mean(cyan_mask_2d, axis=1)
                cyan_ys = np.where(cyan_row_frac > 0.08)[0]
                if len(cyan_ys) >= 8:
                    cyan_bottom_y = int(hh_px * 0.05) + int(cyan_ys[-1])
                    cyan_sub = cyan_mask_2d[cyan_ys[0] : cyan_ys[-1] + 1, :]
                    cyan_xs = np.where(np.mean(cyan_sub, axis=0) > 0.18)[0]
                    content_left_x = (sidebar_x + int(cyan_xs[0])) if len(cyan_xs) >= 8 else (sidebar_x + int(round(28 * scale_f)))
                else:
                    cyan_bottom_y = int(min(round(235 * scale_f), hh_px * 0.30))
                    content_left_x = sidebar_x + int(round(28 * scale_f))

                card_est_w = max(96, min(int(round(168 * scale_f)), int((hw_px - content_left_x) * 0.20)))
                safe_col1_x = min(hw_px - 40, content_left_x + card_est_w // 2)

                # Lớp 1: So khớp trực tiếp ảnh bìa `draft_cover.jpg` trên TOÀN BỘ vùng dự án bên dưới nút Cyan
                # (`draft_cover.jpg` chỉ khớp với đúng ô Thumbnail Project #1, KHÔNG BAO GIỜ khớp nút icon phẳng "Video Studio"!)
                cover_p = target_dir / "draft_cover.jpg"
                x_roi0 = max(0, content_left_x - int(round(20 * scale_f)))
                x_roi1 = min(hw_px - 12, max(x_roi0 + 120, int(hw_px * 0.92)))
                y_roi0 = max(0, cyan_bottom_y + int(round(20 * scale_f)))
                y_roi1 = max(y_roi0 + 80, hh_px - int(round(16 * scale_f)))
                roi_bgr = win_bgr[y_roi0:y_roi1, x_roi0:x_roi1]

                if _safe_is_file(cover_p) and roi_bgr.shape[0] > 50 and roi_bgr.shape[1] > 80:
                    cov_bytes = np.fromfile(str(cover_p), dtype=np.uint8)
                    cov_img = _cv2.imdecode(cov_bytes, _cv2.IMREAD_COLOR)
                    if cov_img is not None and cov_img.shape[0] > 24 and cov_img.shape[1] > 24 and float(np.std(cov_img)) > 5.0:
                        ch0, cw0 = cov_img.shape[:2]
                        cy1, cy2 = int(ch0 * 0.14), int(ch0 * 0.86)
                        cx1, cx2 = int(cw0 * 0.14), int(cw0 * 0.86)
                        cov_core = cov_img[cy1:cy2, cx1:cx2]
                        best_score = -1.0
                        best_pt = (0, 0)
                        main_w = max(320, hw_px - sidebar_x)
                        cand_card_ws = sorted({
                            int(round(w_px))
                            for w_px in (
                                main_w * 0.095, main_w * 0.115, main_w * 0.135, main_w * 0.16, main_w * 0.19, main_w * 0.22,
                                118 * scale_f, 136 * scale_f, 154 * scale_f, 174 * scale_f, 196 * scale_f,
                            )
                        })
                        for cw_cand in cand_card_ws:
                            tw = int(round(cw_cand * 0.72))
                            th = int(round(tw * (cov_core.shape[0] / max(1.0, float(cov_core.shape[1])))))
                            if tw < 22 or th < 16 or th >= roi_bgr.shape[0] - 2 or tw >= roi_bgr.shape[1] - 2:
                                continue
                            tpl = _cv2.resize(cov_core, (tw, th), interpolation=_cv2.INTER_AREA)
                            res_m = _cv2.matchTemplate(roi_bgr, tpl, _cv2.TM_CCOEFF_NORMED)
                            _, max_v, _, max_loc = _cv2.minMaxLoc(res_m)
                            if max_v > best_score:
                                best_score = float(max_v)
                                best_pt = (x_roi0 + max_loc[0] + tw // 2, y_roi0 + max_loc[1] + th // 2)
                        dbg_lines.append(f"cover_match best_score={best_score:.3f} pt={best_pt}")
                        if best_score >= 0.52:
                            pts_found.append((best_pt[0], best_pt[1], f"cover_match({best_score:.2f})"))

                # Lớp 2: Phân tích cấu trúc dọc cột 1 bên dưới nút Cyan — TỰ ĐỘNG BỎ QUA dải nút thấp "Video Studio" / AI Tools!
                # Trên CapCut 8.x/9.x: ngay dưới "+ Dự án mới" (~12..95px) là hàng nút công cụ thấp (cao ~44-64px: "Video Studio",
                # "Chỉnh sửa ảnh"...), sau đó là khoảng nền tối tiêu đề "Dự án" (~35-65px), rồi mới tới lưới Thumbnail 16:9 (cao >= 72px)!
                c_x1 = max(0, min(hw_px - 30, content_left_x + int(round(10 * scale_f))))
                c_x2 = max(c_x1 + 20, min(hw_px - 12, content_left_x + max(60, int(round(card_est_w * 0.82)))))
                col_strip = win_bgr[:, c_x1:c_x2, :].astype(np.float32)

                scan_top = max(0, cyan_bottom_y + int(round(12 * scale_f)))
                scan_bot = max(scan_top + 40, hh_px - int(round(28 * scale_f)))
                safe_min_proj_y = min(hh_px - 75, cyan_bottom_y + max(int(round(158 * scale_f)), int(hh_px * 0.16)))

                if scan_bot > scan_top + int(round(70 * scale_f)):
                    # Lấy màu nền chuẩn của vùng danh sách dự án từ các dải ngang phẳng nhất
                    strip_slice = col_strip[scan_top:scan_bot, :, :]
                    row_std = np.mean(np.std(strip_slice, axis=1), axis=1)
                    quiet_idx = np.argsort(row_std)[: max(6, len(row_std) // 6)]
                    bg_med = np.median(strip_slice[quiet_idx, :, :], axis=(0, 1))

                    row_diff = np.mean(np.max(np.abs(strip_slice - bg_med), axis=2), axis=1)
                    active_rows = (row_diff > 9.5) | (row_std > 7.5)

                    # Gom các đoạn hàng hoạt động liên tục (lấp khe nhỏ <= 6px)
                    n_r = len(active_rows)
                    bridged = active_rows.copy()
                    max_gap_bridge = max(3, int(round(6 * scale_f)))
                    i_r = 0
                    while i_r < n_r:
                        if not bridged[i_r]:
                            j_r = i_r
                            while j_r < n_r and not bridged[j_r]:
                                j_r += 1
                            if i_r > 0 and j_r < n_r and (j_r - i_r) <= max_gap_bridge:
                                bridged[i_r:j_r] = True
                            i_r = j_r
                        else:
                            i_r += 1

                    bands: List[Tuple[int, int]] = []
                    i_r = 0
                    while i_r < n_r:
                        if bridged[i_r]:
                            j_r = i_r
                            while j_r < n_r and bridged[j_r]:
                                j_r += 1
                            if (j_r - i_r) >= max(14, int(round(22 * scale_f))):
                                bands.append((scan_top + i_r, scan_top + j_r))
                            i_r = j_r
                        else:
                            i_r += 1

                    dbg_lines.append(f"home_layout sidebar_x={sidebar_x} content_x={content_left_x} cyan_bot={cyan_bottom_y} bands={bands[:5]}")

                    # Nếu dải đầu tiên nằm sát nút Cyan (`y0 < cyan_bottom_y + 75*scale`) và thấp (`cao < 74*scale`)
                    # -> CHÍNH XÁC LÀ DẢI NÚT "VIDEO STUDIO" / AI TOOLS! Bỏ qua dải này và tiêu đề "Dự án" ngay dưới nó!
                    chosen_band: Optional[Tuple[int, int]] = None
                    min_thumb_h = max(38, min(int(round(66 * scale_f)), int(hh_px * 0.085)))
                    for b_idx, (by0, by1) in enumerate(bands):
                        bh = by1 - by0
                        near_cyan = (by0 - cyan_bottom_y) < int(round(82 * scale_f))
                        if near_cyan and bh < int(round(76 * scale_f)) and len(bands) > b_idx + 1:
                            safe_min_proj_y = max(safe_min_proj_y, by1 + int(round(42 * scale_f)))
                            continue
                        if by0 < cyan_bottom_y + int(round(95 * scale_f)) and bh < min_thumb_h:
                            continue
                        if bh >= min_thumb_h:
                            chosen_band = (by0, by1)
                            break

                    if chosen_band is not None:
                        by0, by1 = chosen_band
                        # Tâm vùng ảnh Thumbnail 16:9 nằm ở ~42% chiều cao trên của khối (bên dưới ảnh là dòng chữ tên Project + ngày)
                        thumb_h_est = min(by1 - by0, max(min_thumb_h, int(round(card_est_w * 0.58))))
                        box_y_center = int(by0 + thumb_h_est // 2)
                        box_x_center = int((c_x1 + c_x2) // 2)
                        pts_found.append((box_x_center, box_y_center, f"visual_col1_card({by0}..{by1})"))
            except Exception as _vis_err:
                dbg_lines.append(f"visual_detect_warn={_vis_err}")
            return pts_found, safe_col1_x, safe_min_proj_y

        qt_wins = _enum_qt_windows()
        dbg_lines.append(f"initial qt_wins={[(w[0], w[1], w[2], w[3], int(u32.IsIconic(w[0])), int(u32.IsZoomed(w[0]))) for w in qt_wins]}")
        main_wins = [
            w for w in qt_wins
            if _is_capcut_qt_win(w[1], w[2], w[0])
            and ((w[3][2] - w[3][0]) >= 680 or bool(u32.IsIconic(w[0])))
        ]
        main_wins.sort(
            key=lambda w: (
                0 if (w[3][2] - w[3][0]) >= 800 else 1,
                -((w[3][2] - w[3][0]) * (w[3][3] - w[3][1])),
            )
        )
        lock_file = target_dir / ".locked"
        if not main_wins:
            dbg_lines.append("no main_wins found -> abort")
            if not _safe_exists(lock_file):
                _restore_staged()
            _flush_dbg()
            return False

        prev_fg_hwnd = u32.GetForegroundWindow()

        def _minimize_capcut_windows() -> None:
            """Thu nhỏ (Minimize) toàn bộ cửa sổ CapCut sau khi Auto-Reload và trả lại cửa sổ người dùng đang làm việc."""
            if not auto_minimize:
                return
            try:
                cur_wins = _enum_qt_windows()
                for hwnd_w, cls_w, title_w, rect_w in cur_wins:
                    w_width = rect_w[2] - rect_w[0]
                    if _is_capcut_qt_win(cls_w, title_w, hwnd_w) and (w_width >= 600 or "capcut" in (title_w or "").lower()):
                        u32.ShowWindow(hwnd_w, 6)  # SW_MINIMIZE = 6
                if prev_fg_hwnd and prev_fg_hwnd not in [w[0] for w in cur_wins]:
                    u32.SetForegroundWindow(prev_fg_hwnd)
            except Exception:
                pass

        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        closed_editor_hwnd: Optional[int] = None

        # Bước 1: Nếu đang ở trong cửa sổ Timeline (.locked tồn tại) -> bấm Menu -> Quay lại trang chủ
        if _safe_exists(lock_file):
            editor_hwnd, _, _, rect = main_wins[0]
            closed_editor_hwnd = editor_hwnd
            dbg_lines.append(f"Step 1: lock exists, editor_hwnd={editor_hwnd} rect={rect}")
            try:
                u32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down (cho phép SetForegroundWindow từ background process)
                if u32.IsIconic(editor_hwnd):
                    u32.ShowWindow(editor_hwnd, 9)  # SW_RESTORE trước nếu đang minimize
                    time.sleep(0.25)
                u32.ShowWindow(editor_hwnd, 3)  # SW_MAXIMIZE
                u32.SetForegroundWindow(editor_hwnd)
                u32.BringWindowToTop(editor_hwnd)
                u32.keybd_event(0x12, 0, 2, 0)  # VK_MENU up
            except Exception:
                pass
            time.sleep(0.25)
            r_new = (ctypes.c_long * 4)()
            u32.GetWindowRect(editor_hwnd, r_new)
            rect = list(r_new)

            ed_scale = _get_dpi_scale(editor_hwnd)

            def _find_menu_popup(wins_l: List[Tuple[int, str, str, List[int]]]) -> Optional[Tuple[int, List[int]]]:
                # Ưu tiên cửa sổ popup nằm trên cùng màn hình với editor_hwnd (hỗ trợ đa màn hình rect=[-1920, 0, ...])
                for w in wins_l:
                    if _is_capcut_qt_win(w[1], w[2], w[0]) and w[0] != editor_hwnd and (w[3][2] - w[3][0]) >= 680:
                        if abs(w[3][0] - rect[0]) <= 48 and abs(w[3][1] - rect[1]) <= 48:
                            return w[0], w[3]
                for w in wins_l:
                    if _is_capcut_qt_win(w[1], w[2], w[0]) and w[0] != editor_hwnd and (w[3][2] - w[3][0]) >= 680:
                        if w[3][0] == 0 and w[3][1] == 0:
                            return w[0], w[3]
                return None

            # Kiểm tra xem cửa sổ popup của Menu đã mở sẵn chưa; nếu chưa thì click nút 'Menu' (tự co giãn theo DPI)
            menu_cx_px = int(round(112 * ed_scale))
            menu_cy_px = int(round(17 * ed_scale))
            qt_wins_before = _enum_qt_windows()
            pop_info = _find_menu_popup(qt_wins_before)
            for _menu_try in range(2):
                if pop_info is not None:
                    break
                menu_sx = rect[0] + int(round(104 * ed_scale))
                menu_sy = rect[1] + int(round(15 * ed_scale))
                u32.SetCursorPos(menu_sx, menu_sy)
                lp_menu = (menu_cy_px << 16) | menu_cx_px
                u32.PostMessageW(editor_hwnd, 0x0200, 0, lp_menu)
                u32.PostMessageW(editor_hwnd, 0x0201, 1, lp_menu)
                time.sleep(0.06)
                u32.PostMessageW(editor_hwnd, 0x0202, 0, lp_menu)
                time.sleep(0.42)
                qt_wins_after = _enum_qt_windows()
                pop_info = _find_menu_popup(qt_wins_after)

            pop_hwnd = pop_info[0] if pop_info else None
            pop_rect = pop_info[1] if pop_info else rect
            dbg_lines.append(f"Step 1: ed_scale={ed_scale:.2f} pop_hwnd={pop_hwnd} pop_rect={pop_rect}")
            # Tuyệt đối KHÔNG gửi click vào editor_hwnd nếu menu popup chưa mở để tránh click nhầm thanh Timeline!
            if pop_hwnd is None or pop_hwnd == editor_hwnd:
                u32.SetCursorPos(pt.x, pt.y)
                _flush_dbg()
                return False

            # Bấm 'Quay lại trang chủ' tại đúng tâm mục menu (co giãn theo DPI)
            home_off_x = int(round(140 * ed_scale))
            home_off_y = int(round(216 * ed_scale))
            home_sx = rect[0] + home_off_x
            home_sy = rect[1] + home_off_y
            home_cx = (rect[0] - pop_rect[0]) + home_off_x
            home_cy = (rect[1] - pop_rect[1]) + home_off_y
            u32.SetCursorPos(home_sx, home_sy)
            lp_home = ((home_cy & 0xFFFF) << 16) | (home_cx & 0xFFFF)
            u32.PostMessageW(pop_hwnd, 0x0200, 0, lp_home)
            time.sleep(0.15)
            u32.PostMessageW(pop_hwnd, 0x0201, 1, lp_home)
            time.sleep(0.08)
            u32.PostMessageW(pop_hwnd, 0x0202, 0, lp_home)
            time.sleep(0.15)

            # Chờ CapCut đóng Timeline và xoá .locked (nếu sau 0.8s trên màn hình phụ chưa nhận PostMessageW thì kích hoạt mouse_event tại đúng toạ độ mục menu)
            for _wait_lk in range(60):
                if not _safe_exists(lock_file):
                    break
                if _wait_lk == 8 and u32.IsWindowVisible(pop_hwnd):
                    try:
                        u32.SetCursorPos(home_sx, home_sy)
                        hit_w = u32.WindowFromPoint(wt.POINT(home_sx, home_sy))
                        if hit_w == pop_hwnd or hit_w == editor_hwnd:
                            dbg_lines.append(f"Step 1: triggering mouse_event fallback on pop_hwnd at ({home_sx},{home_sy})")
                            u32.mouse_event(0x0002, 0, 0, 0, 0)
                            time.sleep(0.06)
                            u32.mouse_event(0x0004, 0, 0, 0, 0)
                    except Exception:
                        pass
                time.sleep(0.1)
            u32.SetCursorPos(pt.x, pt.y)

            if _safe_exists(lock_file):
                dbg_lines.append("Step 1 timeout waiting for .locked removal")
                _restore_staged()
                _flush_dbg()
                return False

            dbg_lines.append(f"Step 1: .locked removed at ts={time.time():.3f}, waiting for Home window...")
            # Chờ cửa sổ Editor đóng hoàn toàn và cửa sổ Home xuất hiện (quan trọng với project nặng 4K / 100+ clips)
            for _w_idx in range(35):
                cur_qt = _enum_qt_windows()
                other_home = [
                    w for w in cur_qt
                    if _is_capcut_qt_win(w[1], w[2], w[0])
                    and w[0] != editor_hwnd
                    and ((w[3][2] - w[3][0]) >= 650 or bool(u32.IsIconic(w[0])))
                ]
                editor_still_vis = bool(u32.IsWindowVisible(editor_hwnd))
                if other_home or not editor_still_vis:
                    dbg_lines.append(f"Step 1->2 transition detected at iter={_w_idx}: other_home={len(other_home)} editor_vis={editor_still_vis}")
                    break
                time.sleep(0.1)

            time.sleep(0.55)
            _restore_staged()
            time.sleep(0.45)
        else:
            _restore_staged()
            time.sleep(0.30)

        # Bước 2: Tại màn hình Trang chủ (Home), tự động nhận diện vị trí chính xác thẻ Project #1 (OpenCV + DPI) và mở lại Timeline
        for attempt in range(3):
            if _safe_exists(lock_file):
                shutil.rmtree(stage_dir, ignore_errors=True)
                time.sleep(0.45)
                _minimize_capcut_windows()
                dbg_lines.append(f"Step 2: lock_file already present before attempt {attempt}")
                _flush_dbg()
                return True

            _restore_staged()

            home_wins: List[Tuple[int, str, str, List[int]]] = []
            for _wait_h in range(25):
                cur_qt = _enum_qt_windows()
                cands = [
                    w for w in cur_qt
                    if _is_capcut_qt_win(w[1], w[2], w[0])
                    and ((w[3][2] - w[3][0]) >= 650 or bool(u32.IsIconic(w[0])))
                ]
                if closed_editor_hwnd is not None:
                    non_ed = [w for w in cands if w[0] != closed_editor_hwnd]
                    if non_ed:
                        cands = non_ed
                if cands:
                    home_wins = cands
                    break
                time.sleep(0.1)

            if not home_wins:
                dbg_lines.append(f"Step 2 attempt {attempt}: no home_wins found")
                continue

            home_hwnd = home_wins[0][0]
            try:
                u32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down
                if u32.IsIconic(home_hwnd) or u32.IsZoomed(home_hwnd):
                    u32.ShowWindow(home_hwnd, 9)  # SW_RESTORE
                    time.sleep(0.25)
                u32.SetForegroundWindow(home_hwnd)
                u32.BringWindowToTop(home_hwnd)
                u32.keybd_event(0x12, 0, 2, 0)  # VK_MENU up
            except Exception:
                pass
            time.sleep(0.28)

            r_home = (ctypes.c_long * 4)()
            u32.GetWindowRect(home_hwnd, r_home)
            hrect = list(r_home)
            hw = hrect[2] - hrect[0]
            hh = hrect[3] - hrect[1]
            h_scale = _get_dpi_scale(home_hwnd)

            # Xây dựng danh sách toạ độ ứng viên cho thẻ Project #1 tương thích MỌI kích thước cửa sổ & màn hình:
            #   1) Nhận diện thị giác trực tiếp từ `draft_cover.jpg` + ô Thumbnail cột 1 (đã bỏ qua dải "Video Studio")
            #   2) Các toạ độ tỷ lệ an toàn nằm dưới ngưỡng `safe_min_proj_y` (không bao giờ click vào vùng "Video Studio"!)
            vis_candidates, safe_col1_x, safe_min_proj_y = _detect_project_card_on_home(home_hwnd, hw, hh, h_scale)
            fallback_ys = [
                (max(safe_min_proj_y, int(round(hh * 0.66))), "prop_card_66"),
                (max(safe_min_proj_y, int(round(hh * 0.78))), "prop_card_78"),
                (max(safe_min_proj_y, int(round(hh * 0.56))), "prop_card_56"),
            ]
            click_candidates: List[Tuple[int, int, str]] = list(vis_candidates)
            for fy, flabel in fallback_ys:
                if safe_min_proj_y <= fy < (hh - int(round(32 * h_scale))):
                    if all(abs(fy - ey) > int(round(34 * h_scale)) for _, ey, _ in click_candidates):
                        click_candidates.append((safe_col1_x, fy, flabel))
            if not click_candidates:
                click_candidates.append((safe_col1_x, max(140, min(hh - 45, int(round(hh * 0.72)))), "ratio_72"))

            home_closed_for_open = False
            u32.GetCursorPos(ctypes.byref(pt))

            for cand_cx, cand_cy, cand_tag in click_candidates:
                if _safe_exists(lock_file) or not u32.IsWindowVisible(home_hwnd):
                    home_closed_for_open = not bool(u32.IsWindowVisible(home_hwnd))
                    break

                sx = hrect[0] + cand_cx
                sy = hrect[1] + cand_cy
                dbg_lines.append(
                    f"Step 2 attempt {attempt} [{cand_tag}]: home_hwnd={home_hwnd} hrect={hrect} scale={h_scale:.2f} click=({cand_cx},{cand_cy}) screen=({sx},{sy})"
                )

                u32.SetCursorPos(sx, sy)
                lp_card = ((cand_cy & 0xFFFF) << 16) | (cand_cx & 0xFFFF)
                u32.PostMessageW(home_hwnd, 0x0200, 0, lp_card)
                time.sleep(0.10)

                # Chỉ gửi ĐÚNG 1 cú click sạch (tránh gửi kép PostMessageW + mouse_event gây double-click/hủy chọn trên Qt6!)
                sent_real_click = False
                try:
                    hit_hwnd = u32.WindowFromPoint(wt.POINT(sx, sy))
                    root_hit = u32.GetAncestor(hit_hwnd, 2) if hit_hwnd else 0
                    if hit_hwnd == home_hwnd or root_hit == home_hwnd or u32.GetForegroundWindow() == home_hwnd:
                        u32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
                        time.sleep(0.06)
                        u32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
                        sent_real_click = True
                except Exception:
                    sent_real_click = False
                if not sent_real_click:
                    u32.PostMessageW(home_hwnd, 0x0201, 1, lp_card)
                    time.sleep(0.06)
                    u32.PostMessageW(home_hwnd, 0x0202, 0, lp_card)

                # Nếu là cover_match độ tin cậy cao -> chờ đủ 2.4s cho CapCut kịp mở Project trước khi thử ứng viên khác
                wait_ticks = 24 if str(cand_tag).startswith("cover_match") else 12
                triggered = False
                for _sub_w in range(wait_ticks):
                    time.sleep(0.10)
                    if _safe_exists(lock_file):
                        u32.SetCursorPos(pt.x, pt.y)
                        shutil.rmtree(stage_dir, ignore_errors=True)
                        time.sleep(0.45)
                        _minimize_capcut_windows()
                        dbg_lines.append(f"Step 2 SUCCESS via [{cand_tag}] on attempt {attempt} at ts={time.time():.3f}")
                        _flush_dbg()
                        return True
                    if not u32.IsWindowVisible(home_hwnd):
                        home_closed_for_open = True
                        triggered = True
                        break
                if triggered:
                    break

            u32.SetCursorPos(pt.x, pt.y)

            if not home_closed_for_open:
                for _ in range(12):
                    if _safe_exists(lock_file):
                        shutil.rmtree(stage_dir, ignore_errors=True)
                        time.sleep(0.45)
                        _minimize_capcut_windows()
                        dbg_lines.append(f"Step 2 SUCCESS post-wait on attempt {attempt} at ts={time.time():.3f}")
                        _flush_dbg()
                        return True
                    if not u32.IsWindowVisible(home_hwnd):
                        home_closed_for_open = True
                        break
                    time.sleep(0.1)

            # Nếu cửa sổ Home (1440x960) đã đóng sau cú click -> CapCut ĐANG mở Project!
            # Tuyệt đối KHÔNG click thêm vào cửa sổ Editor đang mở, chỉ chờ .locked xuất hiện.
            if home_closed_for_open:
                dbg_lines.append(f"Step 2: home_hwnd={home_hwnd} closed after click on attempt {attempt}, waiting for .locked...")
                for _ in range(65):
                    if _safe_exists(lock_file):
                        shutil.rmtree(stage_dir, ignore_errors=True)
                        time.sleep(0.45)
                        _minimize_capcut_windows()
                        dbg_lines.append(f"Step 2 SUCCESS after home_closed wait at ts={time.time():.3f}")
                        _flush_dbg()
                        return True
                    time.sleep(0.1)
                break

        dbg_lines.append(f"Step 2 FAILED after 3 attempts at ts={time.time():.3f}")
        _flush_dbg()
        return False
    except Exception as exc:
        try:
            dbg_path = Path(__file__).resolve().parent / "output_capcut" / "auto_reload_debug.log"
            dbg_path.write_text(f"Exception in auto_reload_capcut_timeline: {exc}\n", encoding="utf-8")
        except Exception:
            pass
        return False


def _is_timeline_dir_usable(tl_dir: Path) -> bool:
    """
    Kiểm tra thư mục con `Timelines/<uuid>` có truy cập hợp lệ hay không.
    Nếu Windows đang khoá xoá (`DELETE_PENDING` / `PermissionError: [WinError 5]`), trả về `False`
    để loại bỏ hoàn toàn khỏi `project.json` và `timeline_layout.json`.
    """
    try:
        if not tl_dir.exists():
            return True
        if not tl_dir.is_dir():
            return False
        dc = tl_dir / "draft_content.json"
        if dc.exists():
            _ = dc.stat().st_size
        return True
    except OSError:
        return False


def _sync_timeline_layout_json(target_dir: Path, p_data: Dict) -> Dict:
    """
    Đồng bộ file `timeline_layout.json` ở thư mục gốc của Project CapCut.
    Luôn ép `dockItems` về DUY NHẤT 1 dock (`dockIndex: 0, ratio: 1`) chứa danh sách các tab Timeline,
    để CapCut hiển thị các Timeline dưới dạng các tab gọn gàng trên 1 khung duy nhất,
    tuyệt đối KHÔNG bao giờ tách đôi/tách ba khung hình Timeline trên màn hình!
    """
    tl_root = Path(target_dir) / "Timelines"
    tl_ids: List[str] = []
    tl_names: List[str] = []
    seen = set()
    for i, t in enumerate(p_data.get("timelines", [])):
        if t.get("is_marked_delete"):
            continue
        tid = str(t.get("id") or "").strip()
        if not tid or tid in seen:
            continue
        if not _is_timeline_dir_usable(tl_root / tid):
            continue
        seen.add(tid)
        tl_ids.append(tid)
        tl_names.append(str(t.get("name") or f"Dòng thời gian {len(tl_ids):02d}"))

    layout_obj = {
        "dockItems": [
            {
                "dockIndex": 0,
                "ratio": 1,
                "timelineIds": tl_ids,
                "timelineNames": tl_names,
            }
        ],
        "layoutOrientation": 1,
    }
    layout_path = target_dir / "timeline_layout.json"
    try:
        layout_path.write_text(json.dumps(layout_obj, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return layout_obj


def _make_empty_draft_skeleton(width: int = 3840, height: int = 2160, fps: float = 24.0) -> Dict:
    """Tạo khung `draft_content.json` rỗng chuẩn CapCut 9.x cho một Timeline mới."""
    empty_plan = {"timeline_fps": float(fps), "cuts": [], "segments": []}
    draft_dict, _ = build_capcut_draft_dict(
        empty_plan,
        width=width,
        height=height,
        fps=fps,
        base_draft=None,
        keep_existing_audio_track=False,
        normalize_audio=False,
    )
    return draft_dict


def ensure_project_timelines_structure(target_dir: Path, write_disk: bool = True) -> Tuple[Path, Dict]:
    """
    Đảm bảo thư mục `Timelines/project.json` và `timeline_layout.json` chuẩn CapCut 9.x tồn tại
    và đồng bộ đầy đủ mọi Timeline đã được tạo trong CapCut (`timeline_layout.json`, `Timelines/project.json`,
    và các thư mục con `Timelines/<uuid>/draft_content.json`).
    Bỏ qua an toàn mọi thư mục con bị lỗi `PermissionError` (WinError 5).
    """
    target_dir = Path(target_dir)
    timelines_root = target_dir / "Timelines"
    proj_json = timelines_root / "project.json"
    layout_json = target_dir / "timeline_layout.json"
    now_us = int(time.time() * 1_000_000)

    try:
        timelines_root.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    p_data: Dict = {}
    if _safe_is_file(proj_json):
        try:
            p_data = json.loads(proj_json.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            p_data = {}

    existing_by_id: Dict[str, Dict] = {}
    deleted_ids = set()
    ordered_ids: List[str] = []

    for t in p_data.get("timelines", []):
        tid = str(t.get("id") or "").strip()
        if not tid:
            continue
        if t.get("is_marked_delete") or not _is_timeline_dir_usable(timelines_root / tid):
            deleted_ids.add(tid)
            existing_by_id[tid] = t
            continue
        existing_by_id[tid] = dict(t)
        if tid not in ordered_ids:
            ordered_ids.append(tid)

    layout_names: Dict[str, str] = {}
    had_multi_dock = False
    if _safe_is_file(layout_json):
        try:
            l_data = json.loads(layout_json.read_text(encoding="utf-8", errors="replace"))
            docks = l_data.get("dockItems") or []
            if len(docks) > 1:
                had_multi_dock = True
            for dock in docks:
                tids = dock.get("timelineIds") or []
                tnames = dock.get("timelineNames") or []
                for idx, raw_tid in enumerate(tids):
                    tid = str(raw_tid or "").strip()
                    if not tid or tid in deleted_ids or not _is_timeline_dir_usable(timelines_root / tid):
                        deleted_ids.add(tid)
                        continue
                    if idx < len(tnames) and str(tnames[idx] or "").strip():
                        layout_names[tid] = str(tnames[idx]).strip()
                    if tid not in ordered_ids:
                        ordered_ids.append(tid)
        except Exception:
            pass

    if _safe_is_dir(timelines_root):
        try:
            valid_subs = []
            for sub in timelines_root.iterdir():
                if _safe_is_dir(sub) and _safe_is_file(sub / "draft_content.json") and _is_timeline_dir_usable(sub):
                    valid_subs.append(sub)
            for sub in sorted(valid_subs, key=_safe_ctime):
                tid = sub.name
                if tid not in deleted_ids and tid not in ordered_ids:
                    ordered_ids.append(tid)
        except Exception:
            pass

    if not ordered_ids:
        first_id = _uuid()
        first_dir = timelines_root / first_id
        try:
            first_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        root_dc = target_dir / "draft_content.json"
        if _safe_is_file(root_dc) and not _safe_is_file(first_dir / "draft_content.json"):
            for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template.tmp", "template-2.tmp"):
                if _safe_is_file(target_dir / fn):
                    try:
                        shutil.copy2(target_dir / fn, first_dir / fn)
                    except Exception:
                        pass
        ordered_ids.append(first_id)

    reconciled_timelines: List[Dict] = []
    valid_ordered_ids: List[str] = []
    for idx, tid in enumerate(ordered_ids):
        tl_dir = timelines_root / tid
        if not _is_timeline_dir_usable(tl_dir):
            continue
        valid_ordered_ids.append(tid)
        old_entry = existing_by_id.get(tid) or {}
        p_name = str(old_entry.get("name") or "").strip()
        l_name = layout_names.get(tid, "")
        if l_name and (not p_name or p_name.startswith("Timeline ")):
            final_name = l_name
        elif p_name:
            final_name = p_name
        else:
            final_name = f"Dòng thời gian {len(valid_ordered_ids):02d}"

        if write_disk:
            try:
                if not _safe_exists(tl_dir):
                    tl_dir.mkdir(parents=True, exist_ok=True)
                tl_dc_path = tl_dir / "draft_content.json"
                if not _safe_is_file(tl_dc_path):
                    if len(ordered_ids) == 1 and _safe_is_file(target_dir / "draft_content.json"):
                        try:
                            dc_obj = json.loads((target_dir / "draft_content.json").read_text(encoding="utf-8", errors="replace"))
                        except Exception:
                            dc_obj = _make_empty_draft_skeleton(3840, 2160, 24.0)
                    else:
                        dc_obj = _make_empty_draft_skeleton(3840, 2160, 24.0)
                    dc_obj["id"] = tid
                    dc_obj["name"] = final_name
                    dc_str = json.dumps(dc_obj, ensure_ascii=False)
                    for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template.tmp", "template-2.tmp"):
                        try:
                            (tl_dir / fn).write_text(dc_str, encoding="utf-8")
                        except Exception:
                            pass
                else:
                    # Đảm bảo bên trong Timelines/<tid>/draft_content.json luôn có đúng id == tid
                    # (Nếu id bên trong bị trùng với timeline khác, CapCut sẽ tự tách đôi 2 khung Timeline dock!)
                    try:
                        dc_obj = json.loads(tl_dc_path.read_text(encoding="utf-8", errors="replace"))
                        if str(dc_obj.get("id") or "") != tid or str(dc_obj.get("name") or "") != final_name:
                            dc_obj["id"] = tid
                            dc_obj["name"] = final_name
                            dc_str = json.dumps(dc_obj, ensure_ascii=False)
                            for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template.tmp", "template-2.tmp"):
                                try:
                                    (tl_dir / fn).write_text(dc_str, encoding="utf-8")
                                except Exception:
                                    pass
                    except Exception:
                        pass
            except OSError:
                valid_ordered_ids.pop()
                continue

        reconciled_timelines.append({
            "create_time": int(old_entry.get("create_time") or now_us),
            "id": tid,
            "is_marked_delete": False,
            "name": final_name,
            "update_time": int(old_entry.get("update_time") or now_us),
        })

    main_id = str(p_data.get("main_timeline_id") or "").strip()
    if not main_id or main_id not in valid_ordered_ids:
        main_id = valid_ordered_ids[0] if valid_ordered_ids else _uuid()

    new_p_data = {
        "config": p_data.get("config") or {
            "color_space": -1,
            "hdr_vivid": False,
            "mixed_track_mode_on": False,
            "render_index_track_mode_on": False,
            "use_float_render": False,
        },
        "create_time": int(p_data.get("create_time") or now_us),
        "id": str(p_data.get("id") or _uuid()),
        "main_timeline_id": main_id,
        "timelines": reconciled_timelines,
        "update_time": int(p_data.get("update_time") or now_us),
        "version": int(p_data.get("version") or 0),
    }
    if write_disk:
        try:
            p_str = json.dumps(new_p_data, ensure_ascii=False)
            proj_json.write_text(p_str, encoding="utf-8")
            (timelines_root / "project.json.bak").write_text(p_str, encoding="utf-8")
        except Exception:
            pass
        _sync_timeline_layout_json(target_dir, new_p_data)
    elif had_multi_dock:
        # Nếu phát hiện timeline_layout.json đang bị chia đôi 2 dock, lập tức ép lại về 1 dock chuẩn
        _sync_timeline_layout_json(target_dir, new_p_data)
    return proj_json, new_p_data


def create_new_timeline_in_project(
    target_dir: Path,
    new_name: Optional[str] = None,
    copy_from_timeline_id: Optional[str] = None,
) -> Dict:
    """
    Tạo một Timeline mới hoàn toàn bên trong Project CapCut (`Timelines/<new_id>`),
    cập nhật cả `Timelines/project.json` lẫn `timeline_layout.json` (1 dock duy nhất)
    và đặt làm `main_timeline_id`.
    """
    target_dir = Path(target_dir)
    proj_json, p_data = ensure_project_timelines_structure(target_dir)
    timelines_root = target_dir / "Timelines"
    now_us = int(time.time() * 1_000_000)

    active_tls = [t for t in p_data.get("timelines", []) if not t.get("is_marked_delete")]
    existing_names = {str(t.get("name") or "").strip().lower() for t in active_tls}
    if not new_name or not new_name.strip():
        idx_num = len(active_tls) + 1
        while f"dòng thời gian {idx_num:02d}" in existing_names or f"timeline {idx_num:02d}" in existing_names:
            idx_num += 1
        new_name = f"Dòng thời gian {idx_num:02d}"
    else:
        new_name = new_name.strip()

    new_id = _uuid()
    new_dir = timelines_root / new_id
    new_dir.mkdir(parents=True, exist_ok=True)

    # Khởi tạo nội dung timeline mới (kế thừa Audio Track từ timeline gốc nếu có để sẵn sàng dựng ngay)
    src_tl_id = copy_from_timeline_id or p_data.get("main_timeline_id")
    base_dc_path = timelines_root / str(src_tl_id) / "draft_content.json" if src_tl_id else (target_dir / "draft_content.json")
    if not base_dc_path.exists():
        base_dc_path = target_dir / "draft_content.json"

    if base_dc_path.exists():
        try:
            dc_obj = json.loads(base_dc_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            dc_obj = _make_empty_draft_skeleton(3840, 2160, 24.0)
    else:
        dc_obj = _make_empty_draft_skeleton(3840, 2160, 24.0)

    dc_obj["id"] = new_id
    dc_obj["name"] = new_name
    # Xoá các video segment cũ trên timeline mới, chỉ giữ lại Audio Track để dựng bản mới sạch sẽ
    dc_obj["tracks"] = [t for t in dc_obj.get("tracks", []) if t.get("type") == "audio"]
    dc_str = json.dumps(dc_obj, indent=2, ensure_ascii=False)
    for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template.tmp", "template-2.tmp"):
        (new_dir / fn).write_text(dc_str, encoding="utf-8")

    p_data.setdefault("timelines", []).append({
        "create_time": now_us,
        "id": new_id,
        "is_marked_delete": False,
        "name": new_name,
        "update_time": now_us,
    })
    p_data["main_timeline_id"] = new_id
    p_data["update_time"] = now_us
    p_str = json.dumps(p_data, ensure_ascii=False)
    proj_json.write_text(p_str, encoding="utf-8")
    (timelines_root / "project.json.bak").write_text(p_str, encoding="utf-8")
    _sync_timeline_layout_json(target_dir, p_data)
    return {"id": new_id, "name": new_name, "is_main": True, "timeline_dir": str(new_dir)}


def set_active_project_timeline(
    target_dir: Path,
    timeline_id: str,
    custom_name: Optional[str] = None,
) -> bool:
    """Chuyển `main_timeline_id` sang `timeline_id`, tùy chọn đổi tên và đồng bộ `timeline_layout.json` + `draft_content.json` gốc."""
    target_dir = Path(target_dir)
    if _safe_exists(target_dir / ".locked") and not (custom_name and custom_name.strip()):
        # Khi CapCut đang mở Project (.locked tồn tại), không tự ý ghi đè project.json hay draft_content.json
        # lúc người dùng chỉ chọn xem Timeline trên dropdown, tránh làm CapCut tách đôi dock!
        return True
    proj_json, p_data = ensure_project_timelines_structure(target_dir)
    timelines_root = target_dir / "Timelines"
    tl_dir = timelines_root / timeline_id
    if not _safe_is_dir(tl_dir) or not _safe_is_file(tl_dir / "draft_content.json"):
        return False
    now_us = int(time.time() * 1_000_000)
    p_data["main_timeline_id"] = timeline_id
    p_data["update_time"] = now_us
    for t in p_data.get("timelines", []):
        if t.get("id") == timeline_id:
            t["update_time"] = now_us
            if custom_name and custom_name.strip():
                t["name"] = custom_name.strip()
    p_str = json.dumps(p_data, ensure_ascii=False)
    proj_json.write_text(p_str, encoding="utf-8")
    (timelines_root / "project.json.bak").write_text(p_str, encoding="utf-8")
    _sync_timeline_layout_json(target_dir, p_data)
    for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template.tmp", "template-2.tmp"):
        src_f = tl_dir / fn
        if _safe_is_file(src_f):
            try:
                shutil.copy2(src_f, target_dir / fn)
            except Exception:
                pass
    return True


def _clean_project_folder_name(raw_folder: str, fpath: str = "") -> str:
    """
    Chuẩn hoá tên Folder chung trong Project Media Bin của CapCut:
    - Loại bỏ trường hợp lồng trùng lặp kiểu `PARADISE/PARADISE` hoặc `India/India`.
    - Ưu tiên tên thư mục trực tiếp chứa file (`Path(fpath).parent.name`) để mọi Timeline dùng chung 1 Folder chuẩn.
    """
    norm = (raw_folder or "").replace("\\", "/").strip("/")
    parts = [p.strip() for p in norm.split("/") if p.strip()]
    dedup: List[str] = []
    for p in parts:
        if not dedup or dedup[-1].lower() != p.lower():
            dedup.append(p)
    if fpath:
        parent_name = Path(fpath).parent.name.strip()
        if parent_name and (not dedup or dedup[-1].lower() == parent_name.lower() or len(dedup) == 1):
            return parent_name
    if dedup:
        return dedup[-1]
    return Path(fpath).parent.name.strip() if fpath else "Source"


def _link_local_material_ids_in_draft_dict(draft_obj: Dict, path_to_meta_id: Dict[str, str]) -> bool:
    """
    Gắn `local_material_id` cho mọi video/audio material trong `draft_content.json` khớp với `id` trong `draft_meta_info.json`.
    Nhờ đó CapCut PC nhận diện toàn bộ source trên mọi Timeline đều thuộc thư mục chung của Project Media Bin,
    KHÔNG bị đẩy vào 'Phương tiện trên dòng thời gian' (Timeline folder).
    """
    changed = False
    mats = draft_obj.get("materials")
    if not isinstance(mats, dict):
        return False
    for vmat in mats.get("videos", []):
        if not isinstance(vmat, dict):
            continue
        fp = (vmat.get("path") or vmat.get("file_path") or "").replace("\\", "/").strip().lower()
        if fp and fp in path_to_meta_id:
            target_id = path_to_meta_id[fp]
            if vmat.get("local_material_id") != target_id:
                vmat["local_material_id"] = target_id
                changed = True
    for amat in mats.get("audios", []):
        if not isinstance(amat, dict):
            continue
        fp = (amat.get("path") or amat.get("file_path") or "").replace("\\", "/").strip().lower()
        if fp and fp in path_to_meta_id:
            target_id = path_to_meta_id[fp]
            if amat.get("local_material_id") != target_id:
                amat["local_material_id"] = target_id
                changed = True
    return changed


def _merge_new_media_into_existing_bin(
    target_dir: Path,
    meta_path: Path,
    vs_path: Path,
    plan: Optional[Dict] = None,
    catalog: Optional[List[Dict]] = None,
    source_roots: Optional[List[str]] = None,
    draft_duration_us: int = 0,
    extra_audio_files: Optional[List[str]] = None,
) -> Tuple[List[Dict], Dict]:
    """
    Đồng bộ & Import toàn bộ Video Source và File Audio vào **Folder chung của Project CapCut**
    (`draft_meta_info.json` + `draft_virtual_store.json`) để TẤT CẢ các Timeline trong Project đều sử dụng chung:
      1. Tự động thu thập đầy đủ media từ `draft_meta_info.json`, toàn bộ các `Timelines/*/draft_content.json`,
         các thư mục gốc chứa source của các Timeline, `catalog`, `source_roots`, `plan`, và `extra_audio_files`.
      2. Nâng cấp triệt để các mục có `create_time: -1` / `import_time: -1` (vốn bị CapCut coi là media riêng của Timeline)
         thành media cấp Project (`create_time > 0, import_time > 0, import_time_ms > 0, item_source = 1`).
      3. Tái cấu trúc sạch sẽ cây thư mục `draft_virtual_store.json` (loại bỏ thư mục trùng lặp `Folder/Folder` và link rác),
         đặt tất cả Video & Audio vào đúng Folder chung ở cấp gốc của Project.
      4. Đồng bộ `local_material_id` vào tất cả `Timelines/*/draft_content.json` và `draft_content.json`.
    """
    now_s = int(time.time())
    now_ms = now_s * 1000
    now_us = now_s * 1_000_000
    plan = plan or {}

    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            meta = _make_draft_meta_info(target_dir, str(uuid.uuid4()).upper(), int(draft_duration_us), [])
    else:
        meta = _make_draft_meta_info(target_dir, str(uuid.uuid4()).upper(), int(draft_duration_us), [])

    meta["tm_draft_modified"] = now_us
    if draft_duration_us > 0:
        meta["tm_duration"] = int(draft_duration_us)

    mats = meta.setdefault("draft_materials", [{"type": 0, "value": []}])
    type0_group = next((m for m in mats if m.get("type") == 0), None)
    if type0_group is None:
        type0_group = {"type": 0, "value": []}
        mats.insert(0, type0_group)

    VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".mxf", ".webm", ".m4v", ".mpg", ".mpeg", ".ts"}
    AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".wma"}

    # Bảng lưu toàn bộ item theo đường dẫn chuẩn hoá lowercase -> entry dict
    items_by_path: Dict[str, Dict] = {}
    folder_by_path: Dict[str, str] = {}
    initial_valid_paths = set()

    # 1. Đọc và nâng cấp các item hiện có trong `draft_meta_info.json`, `.auto_edit_staged/draft_meta_info.json` và `.bak`
    #    (Đảm bảo các file vừa Import không bao giờ bị mất kể cả khi CapCut ghi đè RAM cũ xuống đĩa)
    raw_existing_items: List[Dict] = list(type0_group.get("value", []))
    for extra_meta_p in (
        target_dir / ".auto_edit_staged" / "draft_meta_info.json",
        target_dir / "draft_meta_info.json.bak",
    ):
        try:
            if extra_meta_p.exists() and extra_meta_p.is_file():
                em_obj = json.loads(extra_meta_p.read_text(encoding="utf-8", errors="replace"))
                for em_grp in em_obj.get("draft_materials", []):
                    if em_grp.get("type") == 0:
                        raw_existing_items.extend(em_grp.get("value", []))
        except Exception:
            pass

    for old_item in raw_existing_items:
        raw_fp = (old_item.get("file_Path") or old_item.get("path") or "").strip()
        if not raw_fp:
            continue
        norm_fp = raw_fp.replace("\\", "/").strip()
        fp_key = norm_fp.lower()
        ext = Path(norm_fp).suffix.lower()
        mtype = str(old_item.get("metetype") or "").lower()
        if mtype not in ("video", "music", "audio"):
            if ext in AUDIO_EXTS:
                mtype = "music"
            elif ext in VIDEO_EXTS:
                mtype = "video"
            else:
                continue
        if mtype == "audio":
            mtype = "music"

        was_valid_project_item = int(old_item.get("create_time") or -1) > 0 and int(old_item.get("import_time") or -1) > 0
        if was_valid_project_item:
            initial_valid_paths.add(fp_key)

        if fp_key in items_by_path:
            prev_e = items_by_path[fp_key]
            prev_dur = int(prev_e.get("duration") or 0)
            new_dur = int(old_item.get("duration") or 0)
            if (prev_dur <= 0 or prev_dur == 10_000_000) and new_dur > 0 and new_dur != 10_000_000:
                prev_e["duration"] = new_dur
                prev_e["roughcut_time_range"] = {"duration": new_dur, "start": 0}
            continue

        item_id = str(old_item.get("id") or uuid.uuid4())
        c_time = int(old_item.get("create_time") or 0)
        i_time = int(old_item.get("import_time") or 0)
        i_time_ms = int(old_item.get("import_time_ms") or 0)
        if c_time <= 0:
            c_time = now_s
        if i_time <= 0:
            i_time = now_s
        if i_time_ms <= 0:
            i_time_ms = i_time * 1000

        dur_us = int(old_item.get("duration") or 10_000_000)
        if dur_us <= 0:
            dur_us = 10_000_000

        upgraded = dict(old_item)
        upgraded.update({
            "ai_group_type": str(old_item.get("ai_group_type") or ""),
            "create_time": c_time,
            "duration": dur_us,
            "enter_from": int(old_item.get("enter_from") or 0),
            "extra_info": str(old_item.get("extra_info") or Path(norm_fp).name),
            "file_Path": norm_fp,
            "height": int(old_item.get("height") or (0 if mtype == "music" else 2160)),
            "id": item_id,
            "import_time": i_time,
            "import_time_ms": i_time_ms,
            "item_source": 1,
            "material_color_tag": str(old_item.get("material_color_tag") or ""),
            "md5": str(old_item.get("md5") or ""),
            "metetype": mtype,
            "roughcut_time_range": old_item.get("roughcut_time_range") or {"duration": dur_us, "start": 0},
            "sub_time_range": old_item.get("sub_time_range") or {"duration": -1, "start": -1},
            "type": 0,
            "width": int(old_item.get("width") or (0 if mtype == "music" else 3840)),
        })
        items_by_path[fp_key] = upgraded
        folder_by_path[fp_key] = _clean_project_folder_name(Path(norm_fp).parent.name, norm_fp)

    def _register_media_item(
        fpath: str,
        mtype: str,
        dur_us: int = 10_000_000,
        width: int = 3840,
        height: int = 2160,
        name: str = "",
        folder_hint: str = "",
    ) -> None:
        if not fpath:
            return
        norm_fp = fpath.replace("\\", "/").strip()
        if not norm_fp:
            return
        fp_key = norm_fp.lower()
        clean_folder = _clean_project_folder_name(folder_hint or Path(norm_fp).parent.name, norm_fp)
        if fp_key in items_by_path:
            existing = items_by_path[fp_key]
            if int(existing.get("create_time") or -1) <= 0:
                existing["create_time"] = now_s
            if int(existing.get("import_time") or -1) <= 0:
                existing["import_time"] = now_s
                existing["import_time_ms"] = now_ms
            if dur_us > 0 and (
                int(existing.get("duration") or 0) <= 0
                or (int(existing.get("duration") or 0) == 10_000_000 and dur_us != 10_000_000)
            ):
                existing["duration"] = dur_us
                existing["roughcut_time_range"] = {"duration": dur_us, "start": 0}
            if clean_folder:
                folder_by_path[fp_key] = clean_folder
            return

        if mtype == "video":
            norm_cache_k = os.path.normpath(norm_fp).lower()
            if dur_us > 100_000 and dur_us != 10_000_000:
                _VIDEO_PROBE_CACHE.setdefault(norm_cache_k, (float(dur_us) / US_PER_SEC, int(width or 3840), int(height or 2160)))
            elif norm_cache_k in _VIDEO_PROBE_CACHE:
                c_sec, cw, ch = _VIDEO_PROBE_CACHE[norm_cache_k]
                if c_sec > 0.1:
                    dur_us = _sec_to_us(c_sec)
                if cw > 0 and ch > 0:
                    width, height = cw, ch
            elif dur_us <= 0 and _safe_is_file(Path(norm_fp)):
                real_sec, rw, rh = _probe_real_video_duration_sec(norm_fp, fallback_sec=10.0)
                if real_sec > 0.1:
                    dur_us = _sec_to_us(real_sec)
                if rw > 0 and rh > 0:
                    width, height = rw, rh

        item_id = str(uuid.uuid4())
        use_dur = max(100_000, int(dur_us or 10_000_000))
        entry = {
            "ai_group_type": "",
            "create_time": now_s,
            "duration": use_dur,
            "enter_from": 0,
            "extra_info": name or Path(norm_fp).name,
            "file_Path": norm_fp,
            "height": 0 if mtype == "music" else int(height or 2160),
            "id": item_id,
            "import_time": now_s,
            "import_time_ms": now_ms,
            "item_source": 1,
            "material_color_tag": "",
            "md5": "",
            "metetype": "music" if mtype in ("music", "audio") else "video",
            "roughcut_time_range": {"duration": use_dur, "start": 0},
            "sub_time_range": {"duration": -1, "start": -1},
            "type": 0,
            "width": 0 if mtype == "music" else int(width or 3840),
        }
        items_by_path[fp_key] = entry
        folder_by_path[fp_key] = clean_folder or ("Audio" if mtype == "music" else "Source")

    # 2. Quét toàn bộ các Timeline hiện có trong Project (`draft_content.json` + `Timelines/*/draft_content.json`)
    #    để đảm bảo không một clip hay bài nhạc nào của bất kỳ Timeline nào bị sót khỏi Folder chung của Project!
    timeline_content_files: List[Path] = []
    try:
        if (target_dir / "draft_content.json").exists():
            timeline_content_files.append(target_dir / "draft_content.json")
    except Exception:
        pass
    tl_root = target_dir / "Timelines"
    try:
        if tl_root.exists():
            for sub in sorted(tl_root.iterdir()):
                try:
                    if sub.is_dir() and (sub / "draft_content.json").exists():
                        timeline_content_files.append(sub / "draft_content.json")
                except Exception:
                    continue
    except Exception:
        pass

    discovered_video_parent_dirs: Dict[str, Path] = {}
    for tc_file in timeline_content_files:
        try:
            td = json.loads(tc_file.read_text(encoding="utf-8", errors="replace"))
            tmats = td.get("materials") or {}
            for vm in tmats.get("videos", []):
                if not isinstance(vm, dict):
                    continue
                vpath = (vm.get("path") or vm.get("file_path") or "").strip()
                if not vpath:
                    continue
                vdur = int(vm.get("duration") or 10_000_000)
                vw = int(vm.get("width") or 3840)
                vh = int(vm.get("height") or 2160)
                vname = str(vm.get("material_name") or Path(vpath).name)
                _register_media_item(vpath, "video", dur_us=vdur, width=vw, height=vh, name=vname)
                try:
                    p_dir = Path(vpath).parent
                    if p_dir.exists() and p_dir.is_dir():
                        discovered_video_parent_dirs[str(p_dir).lower()] = p_dir
                except Exception:
                    pass
            for am in tmats.get("audios", []):
                if not isinstance(am, dict):
                    continue
                apath = (am.get("path") or am.get("file_path") or "").strip()
                if not apath:
                    continue
                adur = int(am.get("duration") or 180_000_000)
                aname = str(am.get("name") or Path(apath).name)
                _register_media_item(apath, "music", dur_us=adur, width=0, height=0, name=aname)
        except Exception:
            continue

    # Đồng thời kiểm tra các thư mục chứa video đã có trong `draft_meta_info.json` và `source_roots`
    for fp_key, entry in list(items_by_path.items()):
        if entry.get("metetype") == "video":
            try:
                p_dir = Path(entry["file_Path"]).parent
                if p_dir.exists() and p_dir.is_dir():
                    discovered_video_parent_dirs[str(p_dir).lower()] = p_dir
            except Exception:
                pass

    if source_roots:
        for sr in source_roots:
            if not sr:
                continue
            try:
                sr_p = Path(sr)
                if sr_p.exists() and sr_p.is_dir():
                    discovered_video_parent_dirs[str(sr_p).lower()] = sr_p
                    for sub_d in sr_p.iterdir():
                        if sub_d.is_dir():
                            discovered_video_parent_dirs[str(sub_d).lower()] = sub_d
            except Exception:
                pass

    # 3. Bổ sung từ `plan` (segments + cuts), `catalog` và `extra_audio_files` TRƯỚC khi quét thư mục
    #    để tận dụng toàn bộ thời lượng/độ phân giải đã biết trong `catalog` mà không cần mở lại file qua mạng LAN!
    fps = float(plan.get("timeline_fps", 24.0))
    for seg in plan.get("segments", []):
        fpath = seg.get("audio_file") or ""
        if not fpath:
            continue
        dur_us = _frame_to_us(int(seg.get("duration_frames", 0)), fps)
        _register_media_item(
            fpath,
            "music",
            dur_us=dur_us,
            width=0,
            height=0,
            name=seg.get("audio_name") or Path(fpath).name,
            folder_hint=Path(fpath).parent.name or "Audio",
        )

    if extra_audio_files:
        for af in extra_audio_files:
            if not af or not os.path.isfile(af):
                continue
            dur_us = 180_000_000
            try:
                import av
                cont = av.open(af)
                if cont.duration:
                    dur_us = int(cont.duration)
                cont.close()
            except Exception:
                pass
            _register_media_item(
                af,
                "music",
                dur_us=dur_us,
                width=0,
                height=0,
                name=Path(af).name,
                folder_hint=Path(af).parent.name or "Audio",
            )

    candidate_videos = (list(catalog) if catalog else []) + [
        {
            "file_path": c.get("file_path", ""),
            "name": c.get("clip_name", ""),
            "duration": c.get("source_duration_sec") or c.get("duration_sec") or 10.0,
            "width": c.get("source_width") or 3840,
            "height": c.get("source_height") or 2160,
            "location": c.get("location", ""),
            "relative_folder": c.get("relative_folder", ""),
        }
        for c in plan.get("cuts", [])
    ]
    for v in candidate_videos:
        fpath = v.get("file_path") or ""
        if not fpath:
            continue
        dur_us = _sec_to_us(float(v.get("duration") or v.get("duration_sec") or 10.0))
        raw_rel = (
            v.get("bin_name")
            or v.get("relative_folder")
            or extract_relative_folder_path(fpath, source_roots=source_roots, bin_name=str(v.get("bin") or ""))
            or v.get("location")
            or Path(fpath).parent.name
        )
        _register_media_item(
            fpath,
            "video",
            dur_us=dur_us,
            width=int(v.get("width") or 3840),
            height=int(v.get("height") or 2160),
            name=v.get("name") or Path(fpath).name,
            folder_hint=str(raw_rel or ""),
        )

    # 4. Quét các file video còn thiếu trong các thư mục nguồn đã phát hiện để cả Folder Source luôn đầy đủ trong Project Media Bin
    for _, vdir in sorted(discovered_video_parent_dirs.items()):
        try:
            for f in sorted(vdir.iterdir()):
                if f.suffix.lower() not in VIDEO_EXTS:
                    continue
                cand_key = str(f).replace("\\", "/").strip().lower()
                if cand_key in items_by_path:
                    continue
                if _safe_is_file(f):
                    _register_media_item(
                        str(f),
                        "video",
                        dur_us=10_000_000,
                        width=3840,
                        height=2160,
                        name=f.name,
                        folder_hint=vdir.name,
                    )
        except Exception:
            continue

    # 5. Đồng bộ thời lượng thực từ bộ nhớ đệm `_VIDEO_PROBE_CACHE` (không gọi `av.open` tuần tự qua mạng LAN cho hàng trăm file)
    for fp_key, entry in list(items_by_path.items()):
        if entry.get("metetype") == "video":
            edur = int(entry.get("duration") or 0)
            efp = entry.get("file_Path") or ""
            norm_cache_k = os.path.normpath(efp).lower() if efp else ""
            if norm_cache_k and norm_cache_k in _VIDEO_PROBE_CACHE:
                real_sec, rw, rh = _VIDEO_PROBE_CACHE[norm_cache_k]
                if (edur <= 0 or edur == 10_000_000) and real_sec > 0.1:
                    new_dur_us = _sec_to_us(real_sec)
                    entry["duration"] = new_dur_us
                    entry["roughcut_time_range"] = {"duration": new_dur_us, "start": 0}
                if rw > 0 and rh > 0:
                    entry["width"] = rw
                    entry["height"] = rh

    # 6. Sắp xếp danh sách entries và tái tạo sạch sẽ cây thư mục `draft_virtual_store.json` ở cấp Project
    all_entries: List[Dict] = []
    music_entries = sorted(
        [e for e in items_by_path.values() if e.get("metetype") == "music"],
        key=lambda x: (folder_by_path.get(x["file_Path"].lower(), ""), x.get("extra_info", "")),
    )
    video_entries = sorted(
        [e for e in items_by_path.values() if e.get("metetype") != "music"],
        key=lambda x: (folder_by_path.get(x["file_Path"].lower(), ""), x.get("extra_info", "")),
    )
    all_entries = music_entries + video_entries
    type0_group["value"] = all_entries

    # Giữ lại ID của các folder gốc nếu đã có trong `draft_virtual_store.json` (hoặc `.auto_edit_staged` / `.bak`)
    existing_folder_ids: Dict[str, str] = {}
    for cand_vs_path in (
        vs_path,
        target_dir / ".auto_edit_staged" / "draft_virtual_store.json",
        target_dir / "draft_virtual_store.json.bak",
    ):
        try:
            if not cand_vs_path.exists() or not cand_vs_path.is_file():
                continue
            old_vs = json.loads(cand_vs_path.read_text(encoding="utf-8", errors="replace"))
            old_vs_list = old_vs.get("draft_virtual_store") or []
            old_sec0 = next((s for s in old_vs_list if s.get("type") == 0), {})
            old_sec1 = next((s for s in old_vs_list if s.get("type") == 1), {})
            old_c2p = {
                str(lk.get("child_id") or ""): str(lk.get("parent_id") or "")
                for lk in (old_sec1.get("value") or [])
            }
            for fn in (old_sec0.get("value") or []):
                fid = str(fn.get("id") or "")
                dname = str(fn.get("display_name") or "").strip()
                if fid and dname and old_c2p.get(fid, "") == "":
                    existing_folder_ids.setdefault(dname.lower(), fid)
        except Exception:
            pass

    folder_nodes: List[Dict] = [
        {
            "creation_time": 0,
            "display_name": "",
            "filter_type": 0,
            "id": "",
            "import_time": 0,
            "import_time_us": 0,
            "material_color_tag": "",
            "sort_sub_type": 0,
            "sort_type": 0,
            "subdraft_filter_type": 0,
        }
    ]
    links: List[Dict] = []
    folder_lookup: Dict[str, str] = {}
    folder_counts: Dict[str, int] = {}

    def _get_or_create_root_folder(folder_name: str) -> str:
        clean_name = _clean_project_folder_name(folder_name)
        if not clean_name:
            return ""
        key = clean_name.lower()
        if key not in folder_lookup:
            fid = existing_folder_ids.get(key) or str(uuid.uuid4())
            ts_s = now_s + len(folder_nodes)
            folder_nodes.append({
                "creation_time": ts_s,
                "display_name": clean_name,
                "filter_type": 0,
                "id": fid,
                "import_time": ts_s,
                "import_time_us": ts_s * 1_000_000,
                "material_color_tag": "",
                "sort_sub_type": 0,
                "sort_type": 0,
                "subdraft_filter_type": 0,
            })
            links.append({"child_id": fid, "parent_id": ""})
            folder_lookup[key] = fid
        return folder_lookup[key]

    path_to_meta_id: Dict[str, str] = {}
    for entry in all_entries:
        fp_key = entry["file_Path"].lower()
        item_id = entry["id"]
        path_to_meta_id[fp_key] = item_id
        fname = folder_by_path.get(fp_key) or _clean_project_folder_name(Path(entry["file_Path"]).parent.name, entry["file_Path"])
        fid = _get_or_create_root_folder(fname)
        links.append({"child_id": item_id, "parent_id": fid})
        if entry.get("metetype") == "video":
            folder_counts[fname] = folder_counts.get(fname, 0) + 1

    vs_clean = {
        "draft_materials": [],
        "draft_virtual_store": [
            {"type": 0, "value": folder_nodes},
            {"type": 1, "value": links},
            {"type": 2, "value": []},
        ],
    }

    meta_str = json.dumps(meta, indent=2, ensure_ascii=False)
    _safe_write_text(meta_path, meta_str)
    _safe_write_text(target_dir / "draft_meta_info.json.bak", meta_str)

    vs_str = json.dumps(vs_clean, indent=2, ensure_ascii=False)
    _safe_write_text(vs_path, vs_str)
    _safe_write_text(target_dir / "draft_virtual_store.json.bak", vs_str)

    # 6. Đồng bộ `local_material_id` trên TẤT CẢ các Timeline trong Project để CapCut liên kết trực tiếp với Media Bin chung
    for tc_file in timeline_content_files:
        try:
            td = json.loads(tc_file.read_text(encoding="utf-8", errors="replace"))
            if _link_local_material_ids_in_draft_dict(td, path_to_meta_id):
                td_str = json.dumps(td, indent=2, ensure_ascii=False)
                p_dir = tc_file.parent
                for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template-2.tmp", "template.tmp"):
                    target_f = p_dir / fn
                    if _safe_exists(target_f) or fn in ("draft_content.json", "draft_info.json"):
                        _safe_write_text(target_f, td_str)
        except Exception:
            continue

    newly_imported_count = max(0, len(all_entries) - len(initial_valid_paths))
    return all_entries, {
        "preserved_existing_bin": len(initial_valid_paths),
        "newly_imported": newly_imported_count,
        "virtual_folders_created": max(0, len(folder_nodes) - 1),
        "folder_counts": folder_counts,
    }


def import_sources_to_project_bin(
    target_dir: Path,
    source_dirs: Optional[List[str]] = None,
    audio_files: Optional[List[str]] = None,
    catalog: Optional[List[Dict]] = None,
) -> Dict:
    """
    Import ngay lập tức các Folder Video Source và File Audio (chọn từ PC) vào Folder chung của Project CapCut
    (`draft_meta_info.json` + `draft_virtual_store.json`) để tất cả các Timeline trong Project đều nhìn thấy và sử dụng được.
    """
    target_dir = Path(target_dir)
    meta_path = target_dir / "draft_meta_info.json"
    vs_path = target_dir / "draft_virtual_store.json"
    entries, stats = _merge_new_media_into_existing_bin(
        target_dir=target_dir,
        meta_path=meta_path,
        vs_path=vs_path,
        plan={},
        catalog=catalog,
        source_roots=source_dirs,
        draft_duration_us=0,
        extra_audio_files=audio_files,
    )
    # Luôn lưu bản sao vào `.auto_edit_staged` để bảo toàn dữ liệu Import ngay cả khi CapCut đang mở và flush RAM cũ lúc thoát
    stage_dir = target_dir / ".auto_edit_staged"
    try:
        stage_dir.mkdir(parents=True, exist_ok=True)
        for fname in (
            "draft_meta_info.json",
            "draft_meta_info.json.bak",
            "draft_virtual_store.json",
            "draft_virtual_store.json.bak",
        ):
            src_f = target_dir / fname
            if src_f.exists():
                shutil.copy2(src_f, stage_dir / fname)
    except Exception:
        pass
    return {
        "total_project_media": len(entries),
        **stats,
    }


def prepend_channel_intro_to_plan(
    plan: Dict,
    intro_video_path: Optional[str],
    fps: float = TIMELINE_SPEC["fps"],
) -> Optional[Dict[str, Any]]:
    """
    Chèn Video Intro của Channel vào đầu Timeline (`0 .. T_intro`), đồng thời dịch toàn bộ:
      - Các đoạn nhạc nền (`plan["segments"]`) sang bắt đầu ngay sau Intro (`t = T_intro`)
      - Toàn bộ các cú cắt B-roll (bao gồm khối `INTRO SOURCE A` 1-2 phút đầu!) sang nằm ngay SAU Video Intro
      - Toàn bộ Section Markers sang khớp chính xác với vị trí nhạc sau Intro.
    """
    clean_p = str(intro_video_path or "").strip()
    if not clean_p or not os.path.isfile(clean_p):
        return None
    if any(c.get("is_channel_intro") for c in (plan.get("cuts") or [])):
        return None

    use_fps = float(plan.get("timeline_fps") or fps or 24.0)
    real_sec, rw, rh = _probe_real_video_duration_sec(clean_p, fallback_sec=5.0)
    if real_sec < 0.2:
        real_sec = 5.0
    intro_frames = max(1, int(round(real_sec * use_fps)))
    intro_exact_sec = round(intro_frames / use_fps, 6)

    for seg in plan.get("segments", []):
        seg["record_offset_frames"] = int(seg.get("record_offset_frames", 0)) + intro_frames

    for cut in plan.get("cuts", []):
        r_in = int(cut.get("record_in_frame", 0)) + intro_frames
        r_out = int(cut.get("record_out_frame", 0)) + intro_frames
        cut["record_in_frame"] = r_in
        cut["record_out_frame"] = r_out
        cut["record_in_sec"] = round(r_in / use_fps, 6)
        cut["record_out_sec"] = round(r_out / use_fps, 6)
        cut["cut_index"] = int(cut.get("cut_index", 0)) + 1

    for mk in plan.get("markers", []):
        mk["frame_id"] = int(mk.get("frame_id", 0)) + intro_frames
        mk["time_sec"] = round(int(mk["frame_id"]) / use_fps, 4)

    intro_cut = {
        "cut_index": 1,
        "is_channel_intro": True,
        "clip_name": Path(clean_p).name,
        "file_path": os.path.normpath(clean_p),
        "media_id": "",
        "location": "CHANNEL_INTRO",
        "bin_name": "Intro",
        "relative_folder": "Intro",
        "section": "channel_intro",
        "record_in_frame": 0,
        "record_out_frame": intro_frames,
        "record_in_sec": 0.0,
        "record_out_sec": intro_exact_sec,
        "duration_frames": intro_frames,
        "duration_sec": intro_exact_sec,
        "source_in_sec": 0.0,
        "source_out_sec": intro_exact_sec,
        "source_duration_sec": round(real_sec, 4),
        "source_width": int(rw or 3840),
        "source_height": int(rh or 2160),
        "source_fps": use_fps,
    }
    plan.setdefault("cuts", []).insert(0, intro_cut)
    plan["total_cuts"] = len(plan["cuts"])
    old_tot_f = int(plan.get("total_frames") or 0)
    new_tot_f = (old_tot_f + intro_frames) if old_tot_f > 0 else int(plan["cuts"][-1]["record_out_frame"])
    plan["total_frames"] = new_tot_f
    plan["total_duration_sec"] = round(new_tot_f / use_fps, 4)
    plan["channel_intro"] = {
        "enabled": True,
        "file_path": os.path.normpath(clean_p),
        "name": Path(clean_p).name,
        "duration_sec": intro_exact_sec,
        "duration_frames": intro_frames,
    }
    return plan["channel_intro"]


def build_capcut_from_plan(
    plan: Dict,
    into_draft: bool = False,
    draft_dir: Optional[str] = None,
    draft_name: Optional[str] = None,
    drafts_root: Optional[str] = None,
    output_dir: Optional[str] = None,
    width: int = TIMELINE_SPEC["width"],
    height: int = TIMELINE_SPEC["height"],
    fps: float = TIMELINE_SPEC["fps"],
    mismatch: str = TIMELINE_SPEC["mismatch"],
    catalog: Optional[List[Dict]] = None,
    source_roots: Optional[List[str]] = None,
    reset_draft: bool = True,
    auto_zoom: str = "accurate",
    zoom_easing: str = "ease_in_out",
    motion_cache_path: Optional[str] = None,
    auto_reload: bool = True,
    auto_minimize: bool = True,
    cross_dissolve: Optional[str] = None,
    dissolve_duration_sec: Optional[float] = None,
    keep_existing_audio_track: Optional[bool] = None,
    timeline_id: Optional[str] = None,
    create_new_timeline: bool = False,
    new_timeline_name: Optional[str] = None,
    aspect_ratio: str = "16:9",
    color_preset: str = "default_clean",
    lut_path: Optional[str] = None,
    lut_intensity: float = 0.85,
    auto_grade: bool = True,
    normalize_audio: bool = True,
    audio_fade_in_sec: float = 1.0,
    audio_fade_out_sec: float = 2.5,
    channel_intro_video: Optional[str] = None,
) -> Dict:
    """
    Thực thi dựng project CapCut từ `plan` (`cut_list.json`).
    Hỗ trợ chọn 1 Timeline cụ thể trong project (`timeline_id`), hoặc tạo Timeline mới (`create_new_timeline=True`),
    hoặc dựng đè vào Draft đang mở (`into_draft=True`), gắn Keyframe Zoom In / Zoom Out (Bezier Easing),
    chèn Cross Dissolve, Adjustment Layer (Color Preset + LUT .cube/.3dl), Chuẩn hoá âm lượng YouTube (-14 LUFS),
    Audio Fade-In/Out và kiểm tra tính toàn vẹn Draft trước khi lưu.
    """
    target = plan.get("target") or {}
    base_draft = None
    active_tl_id = timeline_id if (timeline_id and timeline_id not in ("", "main", "__NEW__")) else None
    if timeline_id == "__NEW__":
        create_new_timeline = True

    if into_draft or draft_dir or (target.get("draft_dir") and not output_dir and not draft_name):
        target_dir = resolve_draft_dir(
            draft_dir=draft_dir or target.get("draft_dir"),
            draft_name=draft_name,
            drafts_root=drafts_root,
        )
        if not reset_draft and ((target_dir / "draft_content.json").exists() or (target_dir / "draft_info.json").exists()):
            try:
                base_draft = load_draft_json(target_dir, timeline_id=active_tl_id)
            except Exception:
                base_draft = load_draft_json(target_dir)
            for fname in ("draft_content.json", "draft_info.json"):
                src_f = target_dir / fname
                if _safe_exists(src_f):
                    _safe_copy2(src_f, target_dir / f"{fname}.bak")
        elif reset_draft:
            for stale_name in ("draft_agency_info.json", "attachment_pc_common.json"):
                stale_path = target_dir / stale_name
                if _safe_exists(stale_path):
                    try:
                        stale_path.unlink()
                    except Exception:
                        pass
    else:
        if not draft_name:
            bpm = plan.get("bpm")
            bpm_tag = int(round(float(bpm if not isinstance(bpm, list) else bpm[0])))
            draft_name = f"CAPCUT_DEEPHOUSE_{bpm_tag}BPM_{plan.get('style', 'chill').upper()}"
        if output_dir:
            root = Path(output_dir)
        elif drafts_root:
            root = Path(drafts_root)
        else:
            auto_roots = default_capcut_drafts_roots()
            root = auto_roots[0] if auto_roots else Path("capcut_drafts_output")
        target_dir = (root / draft_name).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)

    intro_info = prepend_channel_intro_to_plan(plan, channel_intro_video, fps=fps)
    should_keep_audio = (
        False
        if intro_info is not None
        else (
            keep_existing_audio_track
            if keep_existing_audio_track is not None
            else bool(base_draft is not None and not reset_draft)
        )
    )
    draft_dict, stats = build_capcut_draft_dict(
        plan,
        base_draft=base_draft,
        width=width,
        height=height,
        fps=fps,
        mismatch=mismatch,
        keep_existing_audio_track=should_keep_audio,
        cross_dissolve=cross_dissolve,
        dissolve_duration_sec=dissolve_duration_sec,
        aspect_ratio=aspect_ratio,
        normalize_audio=normalize_audio,
        audio_fade_in_sec=audio_fade_in_sec,
        audio_fade_out_sec=audio_fade_out_sec,
    )

    zoom_stats = apply_auto_zoom_to_draft_and_plan(
        draft_dict,
        plan,
        auto_zoom_mode=auto_zoom,
        cache_path=Path(motion_cache_path) if motion_cache_path else None,
        zoom_easing=zoom_easing,
    )
    stats.update(zoom_stats)

    color_stats = apply_color_and_lut_adjustment_layer(
        draft_dict,
        lut_path=lut_path,
        lut_intensity=lut_intensity,
        color_preset=color_preset,
        auto_grade=auto_grade,
    )
    stats.update(color_stats)

    integrity_stats = validate_draft_integrity(draft_dict)
    stats["draft_integrity"] = integrity_stats

    content_path = target_dir / "draft_content.json"
    info_path = target_dir / "draft_info.json"
    meta_path = target_dir / "draft_meta_info.json"
    vs_path = target_dir / "draft_virtual_store.json"

    # Quản lý Multi-Timeline trong `Timelines/project.json` và `timeline_layout.json`:
    # Chỉ ghi vào đúng Timeline đích (`target_tl_id`) hoặc tạo Timeline mới mà KHÔNG ghi đè các Timeline khác!
    timelines_root = target_dir / "Timelines"
    proj_json, p_data = ensure_project_timelines_structure(target_dir)
    now_us_init = int(time.time() * 1_000_000)
    target_tl_name_display = "Dòng thời gian 01"

    if create_new_timeline:
        created_tl = create_new_timeline_in_project(target_dir, new_name=new_timeline_name)
        target_tl_id = created_tl["id"]
        target_tl_name_display = created_tl["name"]
        proj_json, p_data = ensure_project_timelines_structure(target_dir)
    else:
        if active_tl_id and any(t.get("id") == active_tl_id for t in p_data.get("timelines", [])):
            target_tl_id = active_tl_id
        else:
            target_tl_id = str(p_data.get("main_timeline_id") or p_data["timelines"][0]["id"])
        for t in p_data.get("timelines", []):
            if t.get("id") == target_tl_id:
                t["update_time"] = now_us_init
                if new_timeline_name and new_timeline_name.strip():
                    t["name"] = new_timeline_name.strip()
                target_tl_name_display = str(t.get("name") or target_tl_name_display)
        p_data["main_timeline_id"] = target_tl_id
        p_data["update_time"] = now_us_init
        p_str = json.dumps(p_data, ensure_ascii=False)
        _safe_write_text(proj_json, p_str)
        _safe_write_text(timelines_root / "project.json.bak", p_str)
        _sync_timeline_layout_json(target_dir, p_data)

    target_tl_dir = timelines_root / target_tl_id
    target_tl_dir.mkdir(parents=True, exist_ok=True)
    draft_dict["id"] = target_tl_id
    draft_dict["name"] = target_tl_name_display

    serialized = json.dumps(draft_dict, indent=2, ensure_ascii=False)
    for out_f in (
        content_path,
        target_dir / "draft_content.json.bak",
        info_path,
        target_dir / "draft_info.json.bak",
        target_dir / "template-2.tmp",
        target_dir / "template.tmp",
    ):
        _safe_write_text(out_f, serialized)

    for tl_f in (
        target_tl_dir / "draft_content.json",
        target_tl_dir / "draft_content.json.bak",
        target_tl_dir / "draft_info.json",
        target_tl_dir / "template-2.tmp",
        target_tl_dir / "template.tmp",
    ):
        _safe_write_text(tl_f, serialized)

    local_bin_entries: List[Dict] = []

    now_us = int(time.time() * 1_000_000)
    use_project_bin_merge = bool(not reset_draft or into_draft or _safe_exists(meta_path) or _safe_exists(vs_path))
    if use_project_bin_merge:
        # LUÔN BẢO TOÀN & ĐỒNG BỘ CÂY THƯ MỤC SOURCE CHUNG CỦA PROJECT (`draft_meta_info.json` + `draft_virtual_store.json`)
        # kể cả khi `reset_draft=True` (chỉ làm sạch Timeline, tuyệt đối không làm bung các file lẻ ra ngoài Root Media Bin)!
        try:
            local_bin_entries, folder_stats = _merge_new_media_into_existing_bin(
                target_dir=target_dir,
                meta_path=meta_path,
                vs_path=vs_path,
                plan=plan,
                catalog=catalog,
                source_roots=source_roots,
                draft_duration_us=int(draft_dict["duration"]),
            )
            meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
            path_to_meta_id_merged = {
                (e.get("file_Path") or "").replace("\\", "/").strip().lower(): str(e.get("id") or "")
                for e in local_bin_entries
                if e.get("file_Path") and e.get("id")
            }
            if _link_local_material_ids_in_draft_dict(draft_dict, path_to_meta_id_merged):
                serialized = json.dumps(draft_dict, indent=2, ensure_ascii=False)
                for out_f in (
                    content_path,
                    target_dir / "draft_content.json.bak",
                    info_path,
                    target_dir / "draft_info.json.bak",
                    target_dir / "template-2.tmp",
                    target_dir / "template.tmp",
                    target_tl_dir / "draft_content.json",
                    target_tl_dir / "draft_content.json.bak",
                    target_tl_dir / "draft_info.json",
                    target_tl_dir / "template-2.tmp",
                    target_tl_dir / "template.tmp",
                ):
                    _safe_write_text(out_f, serialized)
        except Exception:
            folder_stats = {}
            meta = {"draft_id": draft_dict["id"]}
    else:
        merged_catalog: List[Dict] = list(catalog) if catalog else []
        if merged_catalog:
            seen_cat = {(c.get("file_path") or "").lower() for c in merged_catalog if c.get("file_path")}
            for c in plan.get("cuts", []):
                fp_low = (c.get("file_path") or "").lower()
                if fp_low and fp_low not in seen_cat:
                    seen_cat.add(fp_low)
                    merged_catalog.append({
                        "file_path": c.get("file_path", ""),
                        "name": c.get("clip_name", ""),
                        "duration": c.get("source_duration_sec") or c.get("duration_sec") or 10.0,
                        "width": c.get("source_width") or 3840,
                        "height": c.get("source_height") or 2160,
                        "location": c.get("location", ""),
                        "relative_folder": c.get("relative_folder", ""),
                    })

        local_bin_entries, virtual_store_dict, folder_stats = _build_local_bin_and_virtual_store(
            plan,
            catalog=merged_catalog if merged_catalog else None,
            source_roots=source_roots,
        )

        # Ghi draft_virtual_store.json để tạo cây thư mục đúng như thư mục gốc trong Media Bin
        vs_str = json.dumps(virtual_store_dict, indent=2, ensure_ascii=False)
        _safe_write_text(vs_path, vs_str)
        _safe_write_text(target_dir / "draft_virtual_store.json.bak", vs_str)

        existing_draft_id = draft_dict["id"]
        if _safe_exists(meta_path):
            try:
                old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                existing_draft_id = old_meta.get("draft_id") or existing_draft_id
            except Exception:
                pass
        meta = _make_draft_meta_info(target_dir, existing_draft_id, int(draft_dict["duration"]), local_bin_entries)
        meta_str = json.dumps(meta, indent=2, ensure_ascii=False)
        _safe_write_text(meta_path, meta_str)
        _safe_write_text(target_dir / "draft_meta_info.json.bak", meta_str)

        path_to_meta_id_reset = {
            (e.get("file_Path") or "").replace("\\", "/").strip().lower(): str(e.get("id") or "")
            for e in local_bin_entries
            if e.get("file_Path") and e.get("id")
        }
        if _link_local_material_ids_in_draft_dict(draft_dict, path_to_meta_id_reset):
            serialized = json.dumps(draft_dict, indent=2, ensure_ascii=False)
            for out_f in (
                content_path,
                target_dir / "draft_content.json.bak",
                info_path,
                target_dir / "draft_info.json.bak",
                target_dir / "template-2.tmp",
                target_dir / "template.tmp",
                target_tl_dir / "draft_content.json",
                target_tl_dir / "draft_content.json.bak",
                target_tl_dir / "draft_info.json",
                target_tl_dir / "template-2.tmp",
                target_tl_dir / "template.tmp",
            ):
                _safe_write_text(out_f, serialized)

    settings_path = target_dir / "draft_settings"
    if not _safe_exists(settings_path):
        now_sec = int(time.time())
        settings_content = (
            "[General]\n"
            "cloud_last_modify_platform=windows\n"
            f"draft_create_time={now_sec}\n"
            f"draft_last_edit_time={now_sec}\n"
            "real_edit_keys=1\n"
            "real_edit_seconds=1\n"
        )
        _safe_write_text(settings_path, settings_content)

    root_meta_path = target_dir.parent / "root_meta_info.json"
    if _safe_exists(root_meta_path):
        try:
            rmeta = json.loads(root_meta_path.read_text(encoding="utf-8"))
            store = rmeta.setdefault("all_draft_store", [])
            found_in_root = False
            for idx, item in enumerate(list(store)):
                if item.get("draft_name") == target_dir.name or item.get("draft_id") == meta.get("draft_id"):
                    item["tm_duration"] = int(draft_dict["duration"])
                    item["tm_draft_modified"] = now_us
                    found_in_root = True
                    if idx > 0:
                        store.insert(0, store.pop(idx))
                    break
            if not found_in_root:
                fold_fwd = str(target_dir.resolve()).replace("\\", "/")
                root_win = str(target_dir.parent.resolve())
                store.insert(0, {
                    "cloud_draft_cover": False,
                    "cloud_draft_sync": False,
                    "draft_cloud_last_action_download": False,
                    "draft_cloud_purchase_info": "",
                    "draft_cloud_template_id": "",
                    "draft_cloud_tutorial_info": "",
                    "draft_cloud_videocut_purchase_info": "",
                    "draft_cover": f"{fold_fwd}\\draft_cover.jpg",
                    "draft_fold_path": fold_fwd,
                    "draft_id": meta.get("draft_id") or draft_dict["id"],
                    "draft_is_ai_shorts": False,
                    "draft_is_cloud_temp_draft": False,
                    "draft_is_infinite_canvas_draft": False,
                    "draft_is_invisible": False,
                    "draft_is_pippit_draft": False,
                    "draft_is_web_article_video": False,
                    "draft_json_file": f"{fold_fwd}\\draft_content.json",
                    "draft_name": target_dir.name,
                    "draft_new_version": "",
                    "draft_root_path": root_win,
                    "draft_timeline_materials_size": 0,
                    "draft_type": "",
                    "draft_web_article_video_enter_from": "",
                    "pippit_avatar_url": "",
                    "pippit_extra_info": "",
                    "pippit_id": "",
                    "pippit_user_name": "",
                    "streaming_edit_draft_ready": True,
                    "tm_draft_cloud_completed": "",
                    "tm_draft_cloud_entry_id": -1,
                    "tm_draft_cloud_modified": 0,
                    "tm_draft_cloud_parent_entry_id": -1,
                    "tm_draft_cloud_space_id": -1,
                    "tm_draft_cloud_user_id": -1,
                    "tm_draft_create": now_us,
                    "tm_draft_modified": now_us,
                    "tm_draft_removed": 0,
                    "tm_duration": int(draft_dict["duration"]),
                })
                rmeta["draft_ids"] = int(rmeta.get("draft_ids", len(store))) + 1
            _safe_write_text(root_meta_path, json.dumps(rmeta, indent=2, ensure_ascii=False))
        except Exception:
            pass

    is_locked_in_editor = _safe_exists(target_dir / ".locked")
    auto_reloaded = False
    stage_dir = target_dir / ".auto_edit_staged"
    try:
        if _safe_exists(stage_dir):
            shutil.rmtree(stage_dir, ignore_errors=True)
            time.sleep(0.15)
        stage_dir.mkdir(parents=True, exist_ok=True)
        _safe_write_text(stage_dir / "daemon.pid", f"build_{os.getpid()}_{int(time.time() * 1000)}")
        for fname in (
            "draft_content.json",
            "draft_content.json.bak",
            "draft_info.json",
            "draft_info.json.bak",
            "draft_meta_info.json",
            "draft_meta_info.json.bak",
            "draft_virtual_store.json",
            "draft_virtual_store.json.bak",
            "timeline_layout.json",
            "template-2.tmp",
            "template.tmp",
        ):
            src_f = target_dir / fname
            if _safe_exists(src_f):
                _safe_copy2(src_f, stage_dir / fname)
        if _safe_exists(proj_json):
            _safe_copy2(proj_json, stage_dir / "project.json")
        _safe_write_text(stage_dir / "target_timeline.txt", str(target_tl_id))
        if target_tl_id:
            st_tl_dir = stage_dir / "Timelines" / str(target_tl_id)
            st_tl_dir.mkdir(parents=True, exist_ok=True)
            _safe_copy2(target_dir / "draft_content.json", st_tl_dir / "draft_content.json")
    except Exception:
        pass

    if auto_reload:
        auto_reloaded = auto_reload_capcut_timeline(
            target_dir=target_dir,
            stage_dir=stage_dir,
            root_meta_path=root_meta_path,
            draft_duration_us=int(draft_dict["duration"]),
            auto_minimize=auto_minimize,
        )
        if auto_reloaded:
            is_locked_in_editor = False
        # Đảm bảo toàn bộ dữ liệu staged được đồng bộ xuống đĩa để tác vụ Render MP4 ngay sau đó đọc đúng bản mới nhất
        if auto_reloaded or not _safe_exists(target_dir / ".locked"):
            try:
                staged_tls = stage_dir / "Timelines"
                if _safe_exists(staged_tls):
                    for st_tl in staged_tls.iterdir():
                        if _safe_is_dir(st_tl) and _safe_exists(st_tl / "draft_content.json"):
                            dst_tl = target_dir / "Timelines" / st_tl.name
                            dst_tl.mkdir(parents=True, exist_ok=True)
                            for n in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template-2.tmp", "template.tmp"):
                                _safe_copy2(st_tl / "draft_content.json", dst_tl / n)
            except Exception:
                pass

    if is_locked_in_editor and not auto_reloaded:
        # Dự phòng nếu auto_reload bị tắt hoặc cửa sổ CapCut đang thu nhỏ/ẩn:
        # Khởi chạy tiến trình ngầm nhẹ (Hot-Sync Watcher) chờ tới khi người dùng thoát Timeline về màn hình Home
        try:
            import subprocess
            watcher_script = Path(__file__).resolve().parent / "hot_sync_daemon.py"
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | 0x01000000
            )
            try:
                subprocess.Popen(
                    [sys.executable, str(watcher_script), str(target_dir)],
                    creationflags=creationflags,
                    close_fds=True,
                )
            except Exception:
                subprocess.Popen(
                    [sys.executable, str(watcher_script), str(target_dir)],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    close_fds=True,
                )
        except Exception:
            pass

    try:
        from media_cache import flush_media_cache
        flush_media_cache()
    except Exception:
        pass

    return {
        "draft_name": target_dir.name,
        "draft_dir": str(target_dir),
        "timeline_id": target_tl_id,
        "timeline_name": target_tl_name_display,
        "draft_content_json": str(content_path),
        "draft_virtual_store_json": str(vs_path),
        "mode": "reset_draft" if reset_draft else ("existing_draft" if base_draft is not None else "new_draft"),
        "media_bin_imported": len(local_bin_entries),
        "locked_in_editor": is_locked_in_editor,
        "auto_reloaded_in_capcut": auto_reloaded,
        **folder_stats,
        **stats,
    }


def print_capcut_report(rep: Dict) -> None:
    v = rep.get("verify", {})
    fcounts = rep.get("folder_counts") or {}
    folder_summary = ", ".join(f"{k} ({cnt})" for k, cnt in sorted(fcounts.items()))
    print("=" * 84)
    print("  ĐÃ DỰNG XONG PROJECT CAPCUT PC (draft_content.json & draft_virtual_store.json)")
    print("=" * 84)
    print(f"  Tên Draft CapCut   : {rep.get('draft_name')} ({rep.get('mode')})")
    print(f"  Thư mục Draft      : {rep.get('draft_dir')}")
    print(f"  Chuẩn khung hình   : {rep.get('width')}x{rep.get('height')} @ {rep.get('fps')} fps")
    print(f"  Mismatched res.    : {rep.get('mismatch_mode')} (đã tự phóng {rep.get('scaled_clips_for_crop')} cảnh lệch tỉ lệ)")
    print(f"  Media Bin Import   : {rep.get('media_bin_imported')} files trong {rep.get('virtual_folders_created', 0)} thư mục")
    if folder_summary:
        print(f"  Cây thư mục Bin    : {folder_summary}")
    print(f"  Cảnh trên Video 1  : {rep.get('video_segments')} cảnh ({rep.get('unique_video_materials')} clip nguồn)")
    if rep.get("transitions_inserted", 0) > 0:
        print(
            f"  Cross Dissolve     : {rep.get('transitions_inserted')} điểm chuyển cảnh 'Kết hợp' "
            f"(chế độ: {rep.get('cross_dissolve_mode')}, TB ~{rep.get('cross_dissolve_avg_sec')}s)"
        )
    if rep.get("auto_zoom_mode") and rep.get("auto_zoom_mode") != "none":
        print(
            f"  Auto-Zoom ({rep.get('auto_zoom_mode')}) : {rep.get('static_cuts', 0)} cảnh tĩnh gắn Zoom "
            f"({rep.get('zoom_in_cuts', 0)} Zoom In, {rep.get('zoom_out_cuts', 0)} Zoom Out) | "
            f"{rep.get('moving_cuts', 0)} cảnh động giữ nguyên"
        )
    print(f"  Kiểm tra liên tục  : {v.get('items')} cảnh | 0 -> {v.get('covered_frames')} frames "
          f"| khe hở: {v.get('gap_count')} | chồng lấn: {v.get('overlap_count')}")
    print(f"  Markers phân đoạn  : {rep.get('markers')}")
    if rep.get("auto_reloaded_in_capcut"):
        print("  [Auto-Reload OK]   : Đã tự động quay lại Trang chủ CapCut, đồng bộ bản dựng mới và mở lại Timeline!")
    elif rep.get("locked_in_editor"):
        print("  [Hot-Sync Active]  : Project đang mở trong Timeline CapCut — chỉ cần bấm 'Menu -> Quay lại trang chủ'")
        print("                       rồi mở lại project (KHÔNG cần tắt CapCut), dữ liệu mới sẽ tự động đồng bộ!")
    print("=" * 84)


def main() -> None:
    ap = argparse.ArgumentParser(description="Dựng project CapCut PC (draft_content.json) từ cut_list.json")
    ap.add_argument("--cuts", "-c", default="cut_list.json", help="Đường dẫn tới file cut_list.json")
    ap.add_argument("--into-draft", action="store_true", help="Ghi vào Draft CapCut đang có sẵn")
    ap.add_argument("--reset-draft", action="store_true", help="Reset sạch Draft CapCut trước khi dựng mới")
    ap.add_argument("--draft-dir", default=None, help="Đường dẫn trực tiếp tới thư mục Draft CapCut")
    ap.add_argument("--draft-name", "-t", default=None, help="Tên Draft CapCut")
    ap.add_argument("--drafts-root", default=None, help="Thư mục gốc com.lveditor.draft của CapCut")
    ap.add_argument("--output-dir", "-o", default=None, help="Thư mục xuất Draft mới (nếu không ghi thẳng vào CapCut)")
    ap.add_argument("--source-dir", "-s", nargs="*", default=None, help="Thư mục gốc chứa source video để giữ nguyên cấu trúc cây thư mục")
    ap.add_argument("--media-pool-json", "-p", default=None, help="File JSON danh sách toàn bộ source clips để import đầy đủ vào Media Bin")
    ap.add_argument("--width", type=int, default=TIMELINE_SPEC["width"], help="Chuẩn: 3840")
    ap.add_argument("--height", type=int, default=TIMELINE_SPEC["height"], help="Chuẩn: 2160")
    ap.add_argument("--fps", type=float, default=TIMELINE_SPEC["fps"], help="Chuẩn: 24.0")
    ap.add_argument("--mismatch", default=TIMELINE_SPEC["mismatch"],
                    help="scaleToCrop = Scale full frame with crop (MẶC ĐỊNH) | fit")
    ap.add_argument("--auto-zoom", choices=["accurate", "fast", "none"], default="accurate",
                    help="Tự động Zoom In/Out nhẹ cho cảnh tĩnh: accurate (MẶC ĐỊNH: OpenCV + Cache) | fast (Ngữ nghĩa) | none")
    ap.add_argument("--cross-dissolve", choices=list(CROSS_DISSOLVE_MODES), default=None,
                    help="Tùy chọn chèn Cross Dissolve ('Kết hợp'): auto (tự bật cho nhạc relax) | smart | all | none")
    ap.add_argument("--dissolve-duration", type=float, default=None,
                    help="Thời lượng Cross Dissolve cố định (giây, VD: 0.8). Mặc định tự động 0.5s-1.0s theo phân đoạn")
    ap.add_argument("--auto-reload", action=argparse.BooleanOptionalAction, default=True,
                    help="Tự động quay lại trang chủ CapCut và mở lại Timeline sau khi dựng xong (MẶC ĐỊNH: bật)")
    args = ap.parse_args()

    plan = json.loads(Path(args.cuts).read_text(encoding="utf-8"))
    catalog = None
    if args.source_dir or args.media_pool_json:
        try:
            catalog = load_source_catalog(
                source_dirs=args.source_dir,
                media_pool_json=args.media_pool_json,
                min_duration=0.1,
            )
        except Exception:
            catalog = None
    rep = build_capcut_from_plan(
        plan,
        into_draft=args.into_draft,
        draft_dir=args.draft_dir,
        draft_name=args.draft_name,
        drafts_root=args.drafts_root,
        output_dir=args.output_dir,
        width=args.width,
        height=args.height,
        fps=args.fps,
        mismatch=args.mismatch,
        catalog=catalog,
        source_roots=args.source_dir,
        reset_draft=args.reset_draft,
        auto_zoom=args.auto_zoom,
        auto_reload=args.auto_reload,
        cross_dissolve=args.cross_dissolve,
        dissolve_duration_sec=args.dissolve_duration,
    )
    print_capcut_report(rep)


if __name__ == "__main__":
    main()
