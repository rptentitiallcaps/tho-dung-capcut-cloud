# -*- coding: utf-8 -*-
"""
cloud_solver.py — Lõi Thuật Toán Cloud ("Cloud Brain") cho Thợ Dựng — CapCut trên Firebase
==========================================================================================
Chạy 100% trong bộ nhớ RAM trên Cloud Functions (Python 3.11) mà không phụ thuộc ổ cứng máy trạm:
  1. `solve_cloud_cut_plan`: Lập kế hoạch cắt theo nhịp nhạc Deep House / Relax + Walter Murch's Rule of Six
     + Loop tự động khi thiếu source + Cross Dissolve thông minh.
  2. `solve_cloud_autograde_batch`: Giải bài toán cân bằng trắng vòng kín (2-loop WB), cân bằng mật độ sáng
     Post-WB Exposure, 3D LUT thích ứng (`LUTTEST10.cube`), khóa biên nghiêm ngặt Ceiling (960/1023) &
     Floor (128/1023 ngày / 64/1023 đêm) và trộn công thức `CLOUD_COLOR_PRESETS` (10 thanh LumiHub + 8 kênh HSL)
     từ gói mẫu pixel nén siêu nhẹ (~6–10 KB/clip, không cần upload video 4K!).
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from .autograde_engine import (
    DAY_SHADOW_FLOOR_10BIT,
    DEFAULT_REDONE_LUT_PATH,
    HIGHLIGHT_CEIL_10BIT,
    NIGHT_SHADOW_FLOOR_10BIT,
    _apply_full_pipeline_to_rgb,
    _clamp,
    _map_autograde_to_capcut_lumihub,
    _synthesize_rgb_from_fallback_stats,
    analyze_hilo,
    apply_capcut_lumihub_to_rgb,
    compute_frame_stats,
    compute_post_wb_exposure,
    compute_wb,
    determine_lift_offset,
    load_cube_lut,
)
from .plan_cuts_engine import (
    CROSS_DISSOLVE_MODES,
    DEFAULT_STYLE,
    STYLES,
    create_multi_segment_plan,
)

# 11 Preset chuẩn trên UI (thứ tự chính thức: Mặc định -> Điện ảnh -> Nature Vivid -> Ấm áp ->
# Golden Hour -> BNW -> Futuristic -> Sang trọng -> Neon Punk -> Snow HighKey -> Moody Dark)
CLOUD_COLOR_PRESETS: Dict[str, Dict[str, Any]] = {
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
        "label": "Nature Vivid",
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
        "label": "Golden Hour",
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
        "label": "Snow HighKey",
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
        "label": "Moody Dark",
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
}

PUBLIC_PRESET_CATALOG: List[Dict[str, str]] = [
    {"id": "default_clean", "label": "Mặc định"},
    {"id": "teal_orange", "label": "Điện ảnh"},
    {"id": "nature_vivid", "label": "Nature Vivid"},
    {"id": "warm_vlog", "label": "Ấm áp"},
    {"id": "golden_hour", "label": "Golden Hour"},
    {"id": "vintage", "label": "Vintage"},
    {"id": "bnw", "label": "BNW"},
    {"id": "futuristic", "label": "Futuristic"},
    {"id": "cool_tech", "label": "Sang trọng"},
    {"id": "neon_punk", "label": "Neon Punk"},
    {"id": "snow_highkey", "label": "Snow HighKey"},
    {"id": "moody_dark", "label": "Moody Dark"},
]

_BUNDLED_CLOUD_LUT = Path(__file__).resolve().parent / "LUTTEST10.cube"


def _get_cloud_lut_path() -> str:
    if _BUNDLED_CLOUD_LUT.is_file():
        return str(_BUNDLED_CLOUD_LUT)
    return DEFAULT_REDONE_LUT_PATH


def solve_cloud_cut_plan(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Thực thi lập kế hoạch cắt (`plan_cuts`) trên Firebase Cloud Function từ gói dữ liệu JSON:
      - `segments`: danh sách phân tích bài nhạc (`music_data`, `record_offset_frames`, `duration_frames`)
      - `catalog` : danh sách metadata kho clip nguồn (tên, thời lượng, fps, độ phân giải, motion/luma stats)
    """
    segments = payload.get("segments") or []
    catalog = payload.get("catalog") or []
    if not segments:
        raise ValueError("Thiếu dữ liệu phân tích âm nhạc (`segments`) gửi lên Cloud Brain.")
    if not catalog:
        raise ValueError("Thiếu danh mục kho video nguồn (`catalog`) gửi lên Cloud Brain.")

    style = str(payload.get("style") or DEFAULT_STYLE).strip().lower()
    if style not in STYLES:
        style = DEFAULT_STYLE

    cross_dissolve = str(payload.get("cross_dissolve") or "auto").strip().lower()
    if cross_dissolve not in CROSS_DISSOLVE_MODES:
        cross_dissolve = "auto"

    timeline_fps = float(payload.get("timeline_fps") or 24.0)
    handle_in_sec = float(payload.get("handle_in_sec") if payload.get("handle_in_sec") is not None else 1.0)
    handle_out_sec = float(payload.get("handle_out_sec") if payload.get("handle_out_sec") is not None else 1.0)
    avoid_repeat_window = int(payload.get("avoid_repeat_window") if payload.get("avoid_repeat_window") is not None else 4)
    seed = int(payload.get("seed") if payload.get("seed") is not None else 7)
    trim_ratio = float(payload.get("trim_ratio") if payload.get("trim_ratio") is not None else 0.15)
    group_by_location = payload.get("group_by_location")
    dissolve_dur = payload.get("dissolve_duration_sec")
    dissolve_dur_sec = float(dissolve_dur) if dissolve_dur is not None else None
    intro_source_a = bool(payload.get("intro_source_a", False))
    source_a_folders = payload.get("source_a_folders") if isinstance(payload.get("source_a_folders"), list) else None
    intro_source_a_max_sec = float(payload.get("intro_source_a_max_sec") if payload.get("intro_source_a_max_sec") is not None else 120.0)
    preserve_seed = bool(payload.get("preserve_seed", False))

    plan = create_multi_segment_plan(
        segments=segments,
        catalog=catalog,
        timeline_fps=timeline_fps,
        style=style,
        handle_in_sec=handle_in_sec,
        handle_out_sec=handle_out_sec,
        avoid_repeat_window=avoid_repeat_window,
        seed=seed,
        trim_ratio=trim_ratio,
        group_by_location=group_by_location,
        cross_dissolve=cross_dissolve,
        dissolve_duration_sec=dissolve_dur_sec,
        intro_source_a=intro_source_a,
        source_a_folders=source_a_folders,
        intro_source_a_max_sec=intro_source_a_max_sec,
        preserve_seed=preserve_seed,
    )
    plan["solved_by"] = "thodung_cloud_engine_v1"
    return plan


def _decode_rgb_samples_from_clip_item(clip_item: Dict[str, Any]) -> Optional[np.ndarray]:
    """Giải mã mảng pixel RGB mẫu (`uint8` base64 -> `float32 [0,1]`) hoặc tổng hợp từ `fallback_stats`."""
    b64_str = str(clip_item.get("rgb_b64") or "").strip()
    if b64_str:
        raw_bytes = base64.b64decode(b64_str)
        n_px = len(raw_bytes) // 3
        if n_px >= 32:
            arr_u8 = np.frombuffer(raw_bytes[: n_px * 3], dtype=np.uint8).reshape((n_px, 3))
            return arr_u8.astype(np.float32) / 255.0

    fb = clip_item.get("fallback_stats")
    if isinstance(fb, dict) and fb:
        return _synthesize_rgb_from_fallback_stats(fb)
    return None


def _merge_preset_and_autograde(
    ag_lh: Optional[Dict[str, Any]],
    preset_key: str,
    auto_grade: bool,
    rgb_01: Optional[np.ndarray] = None,
    floor_norm: float = DAY_SHADOW_FLOOR_10BIT / 1023.0,
    ceil_norm: float = HIGHLIGHT_CEIL_10BIT / 1023.0,
) -> Dict[str, Any]:
    """
    Trộn thông số AutoGrade v2 với Preset màu người dùng lựa chọn trên Cloud,
    đồng thời kiểm tra lại khóa biên Ceiling/Floor sau khi trộn Preset để không bao giờ cháy sáng/sập tối.
    """
    pkey = str(preset_key or "default_clean").strip().lower()
    preset = CLOUD_COLOR_PRESETS.get(pkey) or CLOUD_COLOR_PRESETS["default_clean"]
    has_preset = pkey not in ("none", "default_clean", "auto_grade")
    is_bnw = pkey in ("bnw", "bw_classic")

    base = ag_lh or {}

    def _comb(field: str, lo: float, hi: float) -> float:
        if field == "sharpen":
            if pkey == "vintage":
                return 0.0
            if auto_grade and base:
                v_ag_sh = float(base.get("sharpen", 0.0))
                if v_ag_sh <= 0.001 and (
                    float(base.get("shadow", 0.0)) > 0.035
                    or float(base.get("black", 0.0)) > 0.035
                    or float(base.get("brightness", 0.0)) > 0.06
                ):
                    return 0.0
                v_p_sh = min(0.02, float(preset.get("sharpen", 0.0))) if has_preset else 0.0
                return round(_clamp(max(v_ag_sh, v_p_sh), lo, 0.025), 4)
            return round(_clamp(min(0.025, float(preset.get("sharpen", 0.0))) if has_preset else 0.0, lo, 0.025), 4)
        v = 0.0
        if auto_grade and base:
            v += float(base.get(field, 0.0))
        if has_preset:
            if pkey == "vintage" and field in ("brightness", "contrast", "white", "shadow", "black"):
                # Giữ trọn vẹn độ trầm & roll-off highlight camcorder hoài niệm của preset Vintage kể cả khi bật AutoGrade
                v += float(preset.get(field, 0.0)) * (0.85 if field in ("brightness", "contrast", "white") else 0.5)
            elif auto_grade and field in ("brightness", "contrast", "white", "black", "shadow"):
                # Khi AutoGrade bật, không để các Preset khác phá vỡ mật độ sáng & Ceiling/Floor
                v += float(preset.get(field, 0.0)) * 0.25
            else:
                v += float(preset.get(field, 0.0))
        return round(_clamp(v, lo, hi), 4)

    lumihub = {
        "brightness": _comb("brightness", -0.5, 0.65),
        "contrast": _comb("contrast", -0.5, 0.65),
        "saturation": -0.50 if is_bnw else _comb("saturation", -0.5, 0.8),
        "sharpen": _comb("sharpen", 0.0, 0.5),
        "highlight": round(_clamp(float(base.get("highlight", 0.0)) if (auto_grade and base) else 0.0, -0.65, 0.45), 4),
        "shadow": _comb("shadow", -0.5, 0.65),
        "white": _comb("white", -0.5, 0.65),
        "black": _comb("black", -0.5, 0.65),
        "temperature": _comb("temperature", -0.5, 0.65),
        "tone": _comb("tone", -0.5, 0.65),
        "light_sensation": round(_clamp(float(base.get("light_sensation", 0.0)) if (auto_grade and base) else 0.0, -0.5, 0.5), 4),
        "vignetting": 0.0,
    }

    # Hợp nhất 8 kênh HSL (khóa l_shift của Preset = 0 khi AutoGrade bật để bảo toàn mật độ sáng)
    merged_hsl: Dict[int, Dict[str, Any]] = {}
    if auto_grade and base.get("hsl"):
        for item in base["hsl"]:
            t_id = int(item.get("type", 1))
            merged_hsl[t_id] = {
                "type": t_id,
                "color": str(item.get("color") or "#FFE64444"),
                "h": int(item.get("h", 0)),
                "s": int(item.get("s", 0)),
                "l": int(item.get("l", 0)),
            }

    if has_preset and preset.get("hsl"):
        for src_hsl in preset["hsl"]:
            t_id = int(src_hsl.get("type", 1))
            add_h = int(src_hsl.get("h", 0))
            add_s = int(src_hsl.get("s", 0))
            raw_l = int(src_hsl.get("l", 0))
            add_l = int(round(raw_l * 0.75)) if (auto_grade and pkey == "vintage") else (0 if auto_grade else raw_l)
            if t_id not in merged_hsl:
                merged_hsl[t_id] = {
                    "type": t_id,
                    "color": str(src_hsl.get("color") or "#FFE64444"),
                    "h": max(-100, min(100, add_h)),
                    "s": -100 if is_bnw else max(-100, min(100, add_s)),
                    "l": max(-100, min(100, add_l)),
                }
            else:
                cur = merged_hsl[t_id]
                cur["h"] = max(-100, min(100, cur["h"] + add_h))
                cur["s"] = -100 if is_bnw else max(-100, min(100, cur["s"] + add_s))
                cur["l"] = max(-100, min(100, cur["l"] + add_l))

    hsl_list = [merged_hsl[k] for k in sorted(merged_hsl.keys())]
    lumihub["hsl"] = hsl_list

    # Kiểm định vòng kín lần cuối nếu có mảng mẫu rgb_01 (do Temperature/HSL của Preset có thể dịch nhẹ biên R/G/B)
    if auto_grade and rgb_01 is not None and len(rgb_01) >= 32:
        for _ in range(3):
            sim_px = apply_capcut_lumihub_to_rgb(rgb_01, lumihub)
            sim_y = 0.2126 * sim_px[:, 0] + 0.7152 * sim_px[:, 1] + 0.0722 * sim_px[:, 2]
            p005 = float(np.percentile(sim_y, 0.5))
            p995 = float(np.percentile(sim_y, 99.5))
            changed = False
            if p995 > ceil_norm + 0.0015:
                over = p995 - ceil_norm
                lumihub["white"] = round(_clamp(lumihub["white"] - over * 1.15, -0.50, 0.35), 4)
                lumihub["highlight"] = round(_clamp(lumihub["highlight"] - over * 0.85, -0.65, 0.35), 4)
                changed = True
            if p005 < floor_norm - 0.0015:
                under = floor_norm - p005
                lumihub["black"] = round(_clamp(lumihub["black"] + under * 1.15, -0.35, 0.060), 4)
                lumihub["shadow"] = round(_clamp(lumihub["shadow"] + under * 0.60, -0.35, 0.085), 4)
                if lumihub["shadow"] + lumihub["black"] > 0.105:
                    sc_sb = 0.105 / max(1e-5, lumihub["shadow"] + lumihub["black"])
                    lumihub["shadow"] = round(lumihub["shadow"] * sc_sb, 4)
                    lumihub["black"] = round(lumihub["black"] * sc_sb, 4)
                changed = True
            if not changed:
                break

    return lumihub


def solve_cloud_autograde_batch(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Giải bài toán AutoGrade v2 + Color Preset cho hàng loạt clip trên Firebase Cloud Function.
    """
    clips = payload.get("clips") or []
    auto_grade = bool(payload.get("auto_grade", True))
    color_preset = str(payload.get("color_preset") or "default_clean").strip().lower()
    lut_intensity = _clamp(float(payload.get("lut_intensity", 1.0)), 0.0, 1.0)
    day_floor = int(payload.get("day_shadow_floor") or DAY_SHADOW_FLOOR_10BIT)
    night_floor = int(payload.get("night_shadow_floor") or NIGHT_SHADOW_FLOOR_10BIT)
    hi_ceil = int(payload.get("highlight_ceil") or HIGHLIGHT_CEIL_10BIT)

    lut_data = load_cube_lut(_get_cloud_lut_path()) if auto_grade else None
    grades: Dict[str, Dict[str, Any]] = {}

    for clip_item in clips:
        clip_key = str(clip_item.get("clip_key") or clip_item.get("video_name") or "").strip()
        if not clip_key:
            continue

        if not auto_grade:
            merged_only = _merge_preset_and_autograde(None, color_preset, auto_grade=False)
            grades[clip_key] = {
                "lumihub": {k: v for k, v in merged_only.items() if k != "hsl"},
                "hsl": merged_only.get("hsl", []),
                "report": {"scene_mode": "preset_only", "color_preset": color_preset},
            }
            continue

        rgb_01 = _decode_rgb_samples_from_clip_item(clip_item)
        if rgb_01 is None or len(rgb_01) == 0:
            merged_fb = _merge_preset_and_autograde(None, color_preset, auto_grade=False)
            grades[clip_key] = {
                "lumihub": {k: v for k, v in merged_fb.items() if k != "hsl"},
                "hsl": merged_fb.get("hsl", []),
                "report": {"scene_mode": "fallback_empty", "color_preset": color_preset},
            }
            continue

        frames_hint = max(1, int(clip_item.get("frames_sampled") or 5))
        luma_init = 0.2126 * rgb_01[:, 0] + 0.7152 * rgb_01[:, 1] + 0.0722 * rgb_01[:, 2]
        mean_init = float(np.mean(luma_init))
        p005_init, p25_init, p98_init = [float(v) for v in np.percentile(luma_init, [0.5, 25.0, 98.0])]
        is_night = (mean_init < 0.12) and (p98_init < 0.38)
        max_safe_floor_10bit = int(round((p005_init + 0.042) * 1023.0))
        if is_night:
            scene_mode = "night"
            shadow_floor_10bit = night_floor
        elif max_safe_floor_10bit < day_floor:
            scene_mode = "low_key"
            shadow_floor_10bit = int(max(night_floor, min(day_floor, max_safe_floor_10bit)))
        else:
            scene_mode = "day"
            shadow_floor_10bit = day_floor
        floor_norm = float(shadow_floor_10bit) / 1023.0
        ceil_norm = float(hi_ceil) / 1023.0

        pre_stats = compute_frame_stats(
            rgb_01,
            num_frames_hint=frames_hint,
            floor_norm=floor_norm,
            ceil_norm=ceil_norm,
        )
        wb = compute_wb(pre_stats, rgb_samples=rgb_01, max_iterations=2)
        wb_off = np.array([wb.cdl_offset_r, wb.cdl_offset_g, wb.cdl_offset_b], dtype=np.float32)
        wb_px = np.clip(rgb_01 + wb_off, 0.0, 1.0)
        wb_stats = compute_frame_stats(
            wb_px,
            num_frames_hint=frames_hint,
            floor_norm=floor_norm,
            ceil_norm=ceil_norm,
        )
        expo, exp_px = compute_post_wb_exposure(
            wb_px,
            wb_stats,
            highlight_ceil_10bit=hi_ceil,
        )
        hilo, _ = analyze_hilo(
            rgb_01,
            pre_stats,
            wb,
            shadow_floor_10bit=shadow_floor_10bit,
            highlight_ceil_10bit=hi_ceil,
            exp_px=exp_px,
        )
        lift_offset, lift_scenario = determine_lift_offset(wb, hilo, expo.gain)
        post_px = _apply_full_pipeline_to_rgb(
            rgb_01,
            wb,
            hilo,
            lift_offset,
            expo.gain,
            lut_data,
            floor_norm,
            ceil_norm,
            exposure_offset=expo.exposure_offset,
        )
        raw_ag_lh = _map_autograde_to_capcut_lumihub(
            rgb_01,
            post_px,
            wb,
            hilo,
            lift_offset,
            expo,
            lut_data,
            floor_norm,
            ceil_norm,
            intensity=lut_intensity,
            pre_stats=pre_stats,
        )
        final_lh = _merge_preset_and_autograde(
            raw_ag_lh,
            color_preset,
            auto_grade=True,
            rgb_01=rgb_01,
            floor_norm=floor_norm,
            ceil_norm=ceil_norm,
        )

        sim_final = apply_capcut_lumihub_to_rgb(rgb_01, final_lh)
        sim_y = 0.2126 * sim_final[:, 0] + 0.7152 * sim_final[:, 1] + 0.0722 * sim_final[:, 2]
        post_mean_y = round(float(np.mean(sim_y)), 4)
        post_p005_y = round(max(floor_norm, float(np.percentile(sim_y, 0.5))), 4)
        post_p995_y = round(min(ceil_norm, float(np.percentile(sim_y, 99.5))), 4)

        hsl_out = final_lh.get("hsl") or []
        lumihub_only = {k: v for k, v in final_lh.items() if k != "hsl"}

        grades[clip_key] = {
            "lumihub": lumihub_only,
            "hsl": hsl_out,
            "report": {
                "video_name": str(clip_item.get("video_name") or clip_key),
                "scene_mode": scene_mode,
                "range_limiter": f"{shadow_floor_10bit}-{hi_ceil}",
                "wb_temp": round(float(wb.temp_adj), 3),
                "wb_tint": round(float(wb.tint_adj), 3),
                "wb_tone": wb.tone,
                "lift_scenario": lift_scenario,
                "expo_offset": round(float(expo.exposure_offset), 4),
                "pre_mean_luma": round(float(pre_stats.mean_luma), 4),
                "post_mean_luma": post_mean_y,
                "post_p005_luma": post_p005_y,
                "post_p995_luma": post_p995_y,
                "color_preset": color_preset,
            },
        }

    return {
        "ok": True,
        "solved_by": "firebase_cloud_brain_v1",
        "auto_grade": auto_grade,
        "color_preset": color_preset,
        "clips_graded": len(grades),
        "grades": grades,
    }

