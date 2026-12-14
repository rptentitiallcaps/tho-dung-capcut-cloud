# -*- coding: utf-8 -*-
"""
AutoGrade Engine v2 cho CapCut PC 9.x (Closed-Loop WB + Post-WB Exposure 0.391 + Adaptive LUT)
===============================================================================================
Quy trình 6 bước chuẩn tối ưu:
  #0. Lấy mẫu đa khung (5–7 khung rải đều clip, giữ chi tiết thực), đo P0.5 / P99.5 xấu nhất (worst-case).
  #1. Vùng Near-White W (percentile 85–97%) & Midtone M (25–75%), loại bỏ pixel có kênh >= 250 hoặc <= 5
      (tránh vùng trắng giả trung tính do clip kênh), kết hợp trọng số Neutrality chống sai lệch nền trời/biển xanh.
  #2. Lỗi màu chuẩn hoá theo độ sáng:
        tint_err = (Gw - (Rw + Bw)/2) / Yw
        temp_err = (Rm - Bm) / Ym
  #3. Soft-threshold thay cho if/else:
        shrink(e, T) = sign(e) * max(|e| - T, 0)
        Tint = -shrink(tint_err, T_tint) / K_tint
        Temp = -g * shrink(temp_err, T_temp) / K_temp   (g = 0.5 nếu ấm, 0.9 nếu lạnh)
  #4. Vòng kín (Closed-Loop 2 vòng): Áp WB vòng 1 -> đo phần dư -> cộng thêm Δ = -shrink(dư, T)/K.
  #5. Exposure tính SAU khi Temp/Tint xong (đưa Midtone Luma Ym về chuẩn 0.391 ≈ 400/1023, kèm khóa trần P99.5 <= 960/1023):
        Exposure = clamp((0.391 - Ym) / K_exp, -E_max, +E_max)
  #6. LUT thích ứng & Không chồng chéo Highlights/Shadows:
        i_hi = clamp((pct_hi - 0.2) / 1.8, 0, 1);  i_lo = clamp((pct_lo - 0.2) / 1.8, 0, 1)
        Intensity = max(i_hi, i_lo)
      Không đẩy thêm White/Contrast dương chồng lên S-curve của LUTTEST10.cube; chỉ nén nhẹ khi vượt trần 960/1023.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

# Đường dẫn mặc định tới 3D LUT chuẩn của hệ thống AutoGrade (ưu tiên bản đóng gói sẵn trong thư mục phần mềm)
_BUNDLED_LUTTEST10 = Path(__file__).resolve().parent / "LUTTEST10.cube"
_RESOLVE_LUTTEST10 = Path(r"C:\ProgramData\Blackmagic Design\DaVinci Resolve\Support\LUT\REDONE LUT\LUTTEST10.cube")
DEFAULT_REDONE_LUT_PATH = str(_BUNDLED_LUTTEST10 if _BUNDLED_LUTTEST10.is_file() else _RESOLVE_LUTTEST10)

# Hằng số Range Limiter (10-bit code values trên 1023)
DAY_SHADOW_FLOOR_10BIT = 128     # 128 / 1023 = 0.125122 (Range Limiter cho cảnh ban ngày)
NIGHT_SHADOW_FLOOR_10BIT = 64    # 64 / 1023  = 0.062561 (Range Limiter cho cảnh ban đêm)
HIGHLIGHT_CEIL_10BIT = 960       # 960 / 1023 = 0.938416

# Mục tiêu mật độ sáng đồng nhất (Brightness Density Equalization) cho toàn bộ Timeline:
# - TARGET_MIDTONE_LUMA: chuẩn Midtone (P25–P75) cân bằng giữa cảnh thiếu sáng và cảnh đủ sáng (~0.415)
# - TARGET_BRIGHTNESS_DENSITY: mật độ sáng thân ảnh chuẩn (0.20*P25 + 0.35*P50 + 0.30*Ym + 0.15*P75 ≈ 0.410)
TARGET_MIDTONE_LUMA = 0.415
TARGET_BRIGHTNESS_DENSITY = 0.410
K_EXP = 1.05
E_MAX = 0.14

# Hằng số Soft-Threshold WB (Bước #2, #3, #4)
T_TINT = 0.010
K_TINT = 0.0080
T_TEMP = 0.015
K_TEMP = 0.0110

SOFT_KNEE_PCT = 30.0
SOFT_KNEE_SLOPE = 0.9

# Cache 3D LUT gốc để không phải đọc lại từ ổ cứng cho mỗi clip
_LUT_FILE_CACHE: Dict[str, Tuple[int, np.ndarray]] = {}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def _shrink(e: float, threshold: float) -> float:
    """Toán tử co mềm Soft-threshold: shrink(e, T) = sign(e) * max(|e| - T, 0)."""
    mag = abs(float(e)) - float(threshold)
    if mag <= 0.0:
        return 0.0
    return mag if e >= 0.0 else -mag


@dataclass
class FrameStats:
    mean_r: float
    mean_g: float
    mean_b: float
    mid_r: float
    mid_g: float
    mid_b: float
    hi_r: float
    hi_g: float
    hi_b: float
    neut_r: float
    neut_g: float
    neut_b: float
    mean_luma: float
    p02_luma: float       # Lưu P0.5 worst-case (giữ tên trường để tương thích ngược)
    p98_luma: float       # Lưu P99.5 worst-case (giữ tên trường để tương thích ngược)
    mid_luma: float = 0.435
    hi_luma: float = 0.85
    p25_luma: float = 0.32
    p50_luma: float = 0.42
    p75_luma: float = 0.56
    p90_luma: float = 0.70
    brightness_density: float = 0.425
    ach_mid_frac: float = 0.15
    mod_mid_frac: float = 0.50
    ach_hi_frac: float = 0.20
    aqua_green_frac: float = 0.20
    deep_blue_frac: float = 0.20
    raw_mid_r: float = 0.42
    raw_mid_g: float = 0.42
    raw_mid_b: float = 0.42
    pct_hi: float = 0.0
    pct_lo: float = 0.0
    frames_sampled: int = 1


@dataclass
class WBResult:
    temp_adj: float
    tint_adj: float
    tone: str
    imbalance: float
    hi_confidence: float
    cdl_offset_r: float
    cdl_offset_g: float
    cdl_offset_b: float
    temp_err_init: float = 0.0
    tint_err_init: float = 0.0
    temp_err_residual: float = 0.0
    tint_err_residual: float = 0.0
    iterations: int = 2


@dataclass
class HiLoResult:
    gain_r: float
    gain_g: float
    gain_b: float
    lift_r: float
    lift_g: float
    lift_b: float
    highlight_compressed: bool
    highlight_clipped: bool
    shadow_anchored: bool
    pre_hi_luma: float
    post_hi_luma: float
    shadow_floor_luma: float
    target_floor_norm: float
    target_ceil_norm: float
    i_hi: float = 0.0
    i_lo: float = 0.0
    adaptive_lut_intensity: float = 0.85


@dataclass
class ExposureResult:
    max_hi: float
    abs_max: float
    gain: float
    needs_boost: bool
    needs_cut: bool
    exposure_offset: float = 0.0
    post_wb_ym: float = 0.391


@dataclass
class ClipAutoGradeReport:
    video_path: str
    scene_mode: str              # "day" (128-960) hoặc "night" (64-960)
    shadow_floor_10bit: int      # 128 hoặc 64
    highlight_ceil_10bit: int    # 960
    pre_stats: FrameStats
    wb: WBResult
    hilo: HiLoResult
    lift_scenario: str
    lift_offset: float
    expo: ExposureResult
    post_mean_luma: float
    post_p02_luma: float
    post_p99_luma: float
    post_abs_max: float
    capcut_lumihub: Dict[str, Any]
    generated_cube_path: str = ""


def load_cube_lut(lut_path: str = DEFAULT_REDONE_LUT_PATH) -> Optional[Tuple[int, np.ndarray]]:
    """Đọc file .cube 3D LUT và trả về (size, table[size, size, size, 3])."""
    if not lut_path:
        return None
    norm_p = os.path.abspath(lut_path)
    if norm_p in _LUT_FILE_CACHE:
        return _LUT_FILE_CACHE[norm_p]
    if not os.path.isfile(norm_p):
        return None
    try:
        size = 0
        rows: List[List[float]] = []
        with open(norm_p, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                u = s.upper()
                if u.startswith("LUT_3D_SIZE"):
                    parts = s.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        size = int(parts[1])
                    continue
                if u[0].isalpha():
                    continue
                parts = s.split()
                if len(parts) == 3:
                    try:
                        rows.append([float(parts[0]), float(parts[1]), float(parts[2])])
                    except ValueError:
                        continue
        if size <= 1 and rows:
            cand = int(round(len(rows) ** (1.0 / 3.0)))
            if cand ** 3 == len(rows):
                size = cand
        if size <= 1 or len(rows) != size ** 3:
            return None
        arr = np.array(rows, dtype=np.float32)
        max_v = float(np.max(arr))
        if max_v > 2.0:
            arr /= 4095.0 if max_v > 1024.0 else 1023.0
        arr = np.clip(arr, 0.0, 1.0)
        table = arr.reshape((size, size, size, 3)).transpose((2, 1, 0, 3)).copy()
        _LUT_FILE_CACHE[norm_p] = (size, table)
        return size, table
    except Exception:
        return None


def apply_trilinear_lut(pixels: np.ndarray, size: int, table: np.ndarray) -> np.ndarray:
    """Nội suy trilinear 3D LUT trên mảng pixels (N, 3) trong miền [0, 1]."""
    scaled = np.clip(pixels, 0.0, 1.0) * (size - 1)
    idx0 = np.floor(scaled).astype(np.int32)
    idx0 = np.clip(idx0, 0, size - 2)
    idx1 = idx0 + 1
    frac = scaled - idx0

    r0, g0, b0 = idx0[:, 0], idx0[:, 1], idx0[:, 2]
    r1, g1, b1 = idx1[:, 0], idx1[:, 1], idx1[:, 2]
    fr = frac[:, 0:1]
    fg = frac[:, 1:2]
    fb = frac[:, 2:3]

    c000 = table[r0, g0, b0]
    c100 = table[r1, g0, b0]
    c010 = table[r0, g1, b0]
    c110 = table[r1, g1, b0]
    c001 = table[r0, g0, b1]
    c101 = table[r1, g0, b1]
    c011 = table[r0, g1, b1]
    c111 = table[r1, g1, b1]

    c00 = c000 * (1.0 - fr) + c100 * fr
    c01 = c001 * (1.0 - fr) + c101 * fr
    c10 = c010 * (1.0 - fr) + c110 * fr
    c11 = c011 * (1.0 - fr) + c111 * fr

    c0 = c00 * (1.0 - fg) + c10 * fg
    c1 = c01 * (1.0 - fg) + c11 * fg

    return np.clip(c0 * (1.0 - fb) + c1 * fb, 0.0, 1.0)


def apply_hermite_soft_limiter(
    arr: np.ndarray,
    floor_norm: float,
    ceil_norm: float,
    knee_pct: float = SOFT_KNEE_PCT,
    knee_slope: float = SOFT_KNEE_SLOPE,
) -> np.ndarray:
    """
    Hermite Cubic Soft-Limiter chuẩn:
      - Giữ nguyên vùng Midtone [lo_thresh, hi_thresh]
      - Cuộn mượt vùng Shadow (< lo_thresh) về sát ngưỡng sàn floor_norm (128/1023 cho ban ngày)
      - Cuộn mượt vùng Highlight (> hi_thresh) về sát ngưỡng trần ceil_norm (960/1023)
    """
    rng = ceil_norm - floor_norm
    knee_w = rng * (knee_pct / 100.0)
    lo_thresh = floor_norm + knee_w
    hi_thresh = ceil_norm - knee_w

    out = arr.copy()

    # 1. Highlight Roll-off (vùng > hi_thresh)
    if hi_thresh < 1.0:
        hi_mask = arr > hi_thresh
        if np.any(hi_mask):
            t = np.clip((arr[hi_mask] - hi_thresh) / max(1e-6, 1.0 - hi_thresh), 0.0, 1.0)
            t2 = t * t
            t3 = t2 * t
            h00 = 2.0 * t3 - 3.0 * t2 + 1.0
            h10 = t3 - 2.0 * t2 + t
            h01 = -2.0 * t3 + 3.0 * t2
            m0 = knee_slope * (1.0 - hi_thresh)
            out[hi_mask] = h00 * hi_thresh + h10 * m0 + h01 * ceil_norm

    # 2. Shadow Roll-off (vùng < lo_thresh)
    if lo_thresh > 0.0:
        lo_mask = arr < lo_thresh
        if np.any(lo_mask):
            t = np.clip((lo_thresh - arr[lo_mask]) / max(1e-6, lo_thresh), 0.0, 1.0)
            t2 = t * t
            t3 = t2 * t
            h00 = 2.0 * t3 - 3.0 * t2 + 1.0
            h10 = t3 - 2.0 * t2 + t
            h01 = -2.0 * t3 + 3.0 * t2
            m0 = -knee_slope * lo_thresh
            out[lo_mask] = h00 * lo_thresh + h10 * m0 + h01 * floor_norm

    return np.clip(out, floor_norm, ceil_norm)


def extract_video_frame_rgb(
    video_path: str,
    target_samples: int = 45000,
    num_frames: int = 5,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> Optional[np.ndarray]:
    """
    Bước #0: Lấy mẫu 5 khung keyframe rải đều clip (hoặc trong khoảng [start_sec, end_sec] của cú cắt).
    Sử dụng `container.seek()` nhảy trực tiếp tới bảng chỉ mục Keyframe (`stss`) với `thread_type = NONE`
    và `skip_frame = NONKEY` để chỉ đọc ~5 gói keyframe (~1-2 MB) thay vì demux tuần tự cả file 4K (300-600 MB)
    qua mạng SMB/LAN, giúp tốc độ phân tích 28 clip 4K giảm từ >40s xuống ~1.5s và không bao giờ bị timeout.
    """
    try:
        from media_cache import get_cached_video_rgb
        cached_rgb = get_cached_video_rgb(video_path, start_sec=start_sec, end_sec=end_sec)
        if cached_rgb is not None:
            return cached_rgb
    except Exception:
        pass

    try:
        import av
    except ImportError:
        return None

    collected_frames: List[np.ndarray] = []
    per_frame_samples = max(6000, int(target_samples) // max(1, int(num_frames)))

    def _frame_to_sampled_rgb(frame_obj) -> np.ndarray:
        fw = int(frame_obj.width or 0)
        fh = int(frame_obj.height or 0)
        try:
            cs = av.video.reformatter.Colorspace.ITU709 if (fw >= 1280 or fh >= 720) else av.video.reformatter.Colorspace.DEFAULT
            if fw > 640 and fh > 360:
                rf = frame_obj.reformat(width=480, height=270, format="rgb24", src_colorspace=cs)
            else:
                rf = frame_obj.reformat(format="rgb24", src_colorspace=cs)
            raw_arr = rf.to_ndarray()
        except Exception:
            if fw > 640 and fh > 360:
                raw_arr = frame_obj.to_ndarray(width=480, height=270, format="rgb24")
            else:
                raw_arr = frame_obj.to_ndarray(format="rgb24")
        flat = raw_arr.reshape(-1, 3)
        step = max(1, len(flat) // per_frame_samples)
        return flat[::step].astype(np.float32) / 255.0

    try:
        container = av.open(video_path, metadata_errors="ignore", timeout=(4.5, 4.5))
        if not container.streams.video:
            container.close()
            return None
        stream = container.streams.video[0]
        try:
            stream.thread_type = "NONE"
            stream.codec_context.thread_count = 1
            stream.codec_context.skip_frame = "NONKEY"
        except Exception:
            pass

        tb = float(stream.time_base) if stream.time_base else (1.0 / 30.0)
        dur_sec = 0.0
        if stream.duration and stream.duration > 0:
            dur_sec = float(stream.duration) * tb
        elif container.duration and container.duration > 0:
            dur_sec = float(container.duration) / 1_000_000.0

        win_start = max(0.0, float(start_sec)) if (start_sec is not None and start_sec >= 0.0) else 0.0
        win_end = float(end_sec) if (end_sec is not None and end_sec > win_start + 0.4) else dur_sec
        if dur_sec > 0.5 and win_end > dur_sec:
            win_end = dur_sec
        span_sec = max(0.0, win_end - win_start)

        if span_sec >= 2.0 and num_frames > 1 and tb > 0.0:
            fractions = np.linspace(0.12, 0.88, int(num_frames))
            target_secs = [win_start + float(f) * span_sec for f in fractions]
            last_pts_decoded = -1
            for t_sec in target_secs:
                try:
                    if t_sec > 0.25:
                        seek_pts = max(0, int(round(t_sec / tb)))
                        container.seek(seek_pts, stream=stream, backward=True, any_frame=False)
                    for packet in container.demux(stream):
                        if packet.dts is None:
                            continue
                        if not packet.is_keyframe and collected_frames:
                            continue
                        pkt_pts = int(packet.pts if packet.pts is not None else packet.dts)
                        if pkt_pts == last_pts_decoded and len(target_secs) > 1:
                            continue
                        frames = packet.decode()
                        got_one = False
                        for frame in frames:
                            sampled = _frame_to_sampled_rgb(frame)
                            luma = 0.2126 * sampled[:, 0] + 0.7152 * sampled[:, 1] + 0.0722 * sampled[:, 2]
                            if float(np.mean(luma)) > 0.015 or not collected_frames:
                                collected_frames.append(sampled)
                                last_pts_decoded = pkt_pts
                                got_one = True
                                break
                        if got_one:
                            break
                except Exception:
                    continue

        # Dự phòng demux đầu file nếu clip rất ngắn (< 2s) hoặc seek không trả đủ frame
        if not collected_frames:
            try:
                container.seek(0)
            except Exception:
                pass
            min_gap_sec = max(0.5, (dur_sec * 0.75) / max(1, num_frames - 1)) if (dur_sec >= 2.0 and num_frames > 1) else 0.0
            next_target_sec = 0.0
            decoded_kf_count = 0
            for packet in container.demux(stream):
                if packet.dts is None:
                    continue
                if not packet.is_keyframe and decoded_kf_count > 0:
                    continue
                pkt_sec = float(packet.pts if packet.pts is not None else packet.dts) * tb
                if decoded_kf_count > 0 and dur_sec >= 2.0 and pkt_sec < next_target_sec:
                    continue
                try:
                    frames = packet.decode()
                except Exception:
                    continue
                for frame in frames:
                    sampled = _frame_to_sampled_rgb(frame)
                    luma = 0.2126 * sampled[:, 0] + 0.7152 * sampled[:, 1] + 0.0722 * sampled[:, 2]
                    if float(np.mean(luma)) > 0.015 or not collected_frames:
                        collected_frames.append(sampled)
                    decoded_kf_count += 1
                    next_target_sec = pkt_sec + min_gap_sec
                    break
                if len(collected_frames) >= num_frames:
                    break

        if not collected_frames:
            try:
                for frame in stream.decode(None):
                    collected_frames.append(_frame_to_sampled_rgb(frame))
                    break
            except Exception:
                pass

        container.close()
    except Exception:
        return None

    if not collected_frames:
        return None

    if len(collected_frames) == 1:
        out_rgb = collected_frames[0]
    else:
        out_rgb = np.concatenate(collected_frames, axis=0)
    try:
        from media_cache import put_cached_video_rgb
        put_cached_video_rgb(video_path, out_rgb, start_sec=start_sec, end_sec=end_sec)
    except Exception:
        pass
    return out_rgb


def compute_frame_stats(
    rgb_01: np.ndarray,
    num_frames_hint: int = 5,
    floor_norm: float = DAY_SHADOW_FLOOR_10BIT / 1023.0,
    ceil_norm: float = HIGHLIGHT_CEIL_10BIT / 1023.0,
) -> FrameStats:
    """
    Bước #0 & #1:
      - Đo P0.5 và P99.5 xấu nhất (worst-case) trên tập khung hình lấy mẫu.
      - Vùng Near-White W: Luma percentile 85–97%, loại bỏ chặt các pixel có kênh >= 250/255 hoặc <= 5/255
        (ngăn kênh bị clip tạo vùng trắng "giả trung tính").
      - Vùng Midtone M: Luma percentile 25–75% trên các pixel không clip.
      - Kết hợp trọng số Neutrality mềm trên vùng W để tránh kéo sai Tint khi toàn bộ vùng 85–97% là bầu trời/biển xanh.
    """
    r = rgb_01[:, 0]
    g = rgb_01[:, 1]
    b = rgb_01[:, 2]
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b

    # Chia mảng theo số khung lấy mẫu để tìm P0.5 thấp nhất và P99.5 cao nhất (worst-case)
    n_total = len(luma)
    n_chunks = max(1, min(int(num_frames_hint), n_total // 1000))
    if n_chunks > 1:
        chunks = np.array_split(luma, n_chunks)
        chunks_rgb = np.array_split(rgb_01, n_chunks)
        p05_worst = min(float(np.percentile(c, 0.5)) for c in chunks if len(c) > 0)
        p995_worst = max(float(np.percentile(c, 99.5)) for c in chunks if len(c) > 0)
        hi_gate = max(ceil_norm, 240.0 / 255.0)
        pct_hi_worst = max(
            float(np.mean((cr[:, 0] >= hi_gate) | (cr[:, 1] >= hi_gate) | (cr[:, 2] >= hi_gate)) * 100.0)
            for cr in chunks_rgb if len(cr) > 0
        )
        pct_lo_worst = max(
            float(np.mean(c <= floor_norm) * 100.0)
            for c in chunks if len(c) > 0
        )
    else:
        p05_worst = float(np.percentile(luma, 0.5))
        p995_worst = float(np.percentile(luma, 99.5))
        hi_gate = max(ceil_norm, 240.0 / 255.0)
        pct_hi_worst = float(np.mean((r >= hi_gate) | (g >= hi_gate) | (b >= hi_gate)) * 100.0)
        pct_lo_worst = float(np.mean(luma <= floor_norm) * 100.0)

    # Bước #1: Loại bỏ pixel có kênh >= 250 hoặc <= 5 (trên thang 0..255)
    lo_clip = 5.0 / 255.0
    hi_clip = 250.0 / 255.0
    valid = (
        (r > lo_clip) & (r < hi_clip)
        & (g > lo_clip) & (g < hi_clip)
        & (b > lo_clip) & (b < hi_clip)
    )
    if int(np.sum(valid)) < 100:
        valid = np.ones(len(r), dtype=bool)

    vr, vg, vb, vl = r[valid], g[valid], b[valid], luma[valid]
    mean_r, mean_g, mean_b = float(np.mean(vr)), float(np.mean(vg)), float(np.mean(vb))
    vc = (np.maximum(np.maximum(vr, vg), vb) - np.minimum(np.minimum(vr, vg), vb)) / np.maximum(vl, 0.05)

    aqua_green_frac = float(np.mean((vg > vr + 0.02) & (vb > vr + 0.01)))
    deep_blue_frac = float(np.mean((vb > vg + 0.01) & (vg > vr + 0.01)))

    # Vùng Midtone M (percentile 25–75% của các pixel không bị clip)
    p25, p75 = np.percentile(vl, [25.0, 75.0])
    mid_m = (vl >= p25) & (vl <= p75)
    if int(np.sum(mid_m)) > 50:
        mr, mg, mb, ml, mc = vr[mid_m], vg[mid_m], vb[mid_m], vl[mid_m], vc[mid_m]
        mid_luma = float(np.mean(ml))
        raw_mid_r, raw_mid_g, raw_mid_b = float(np.mean(mr)), float(np.mean(mg)), float(np.mean(mb))
        ach_mid_frac = float(np.mean(mc <= 0.12))
        mod_mid_frac = float(np.mean(mc <= 0.30))

        # Trọng số trung tính thích ứng (Adaptive Neutrality Gate):
        # - Cảnh biển/hồ (Shot 8, Shot 31): dùng sigma hẹp 0.11 để loại bỏ màu nước xanh dương/ngọc khỏi Midtone WB.
        # - Cảnh hẻm núi đá vôi/kiến trúc trong bóng râm (Shot 18, mod_mid_frac > 0.58 & không phải hồ xanh):
        #   mở rộng sigma lên 0.28 để bắt đúng toàn bộ khối đá/tường đang bị ám lạnh thay vì chỉ lấy vài đốm nắng vàng.
        w_mid_tight = np.exp(-((mc / 0.11) ** 2))
        w_mid_broad = np.exp(-((mc / 0.28) ** 2))
        broad_blend = _clamp((mod_mid_frac - 0.58) / 0.22, 0.0, 0.80) * (
            1.0 - _clamp((aqua_green_frac - 0.55) / 0.25, 0.0, 1.0)
        )
        w_mid = (1.0 - broad_blend) * w_mid_tight + broad_blend * w_mid_broad
        w_mid_sum = float(np.sum(w_mid))
        if w_mid_sum > 1e-4:
            mid_r = float(np.sum(mr * w_mid) / w_mid_sum)
            mid_g = float(np.sum(mg * w_mid) / w_mid_sum)
            mid_b = float(np.sum(mb * w_mid) / w_mid_sum)
        else:
            mid_r, mid_g, mid_b = raw_mid_r, raw_mid_g, raw_mid_b
    else:
        mid_r, mid_g, mid_b = mean_r, mean_g, mean_b
        raw_mid_r, raw_mid_g, raw_mid_b = mean_r, mean_g, mean_b
        mid_luma = float(np.mean(vl))
        ach_mid_frac = 0.15
        mod_mid_frac = 0.50

    # Bước #1: Vùng Near-White W (luma percentile 85–99% trên tập pixel đã loại bỏ kênh >=250 và <=5)
    # Ưu tiên các điểm sáng trắng thực sự (du thuyền trắng, tường trắng, mây trắng ở P85..P99 với sigma=0.14)
    p85, p99 = np.percentile(vl, [85.0, 99.0])
    hi_m = (vl >= p85) & (vl <= p99)
    if int(np.sum(hi_m)) > 20:
        hr, hg, hb, hl, hc = vr[hi_m], vg[hi_m], vb[hi_m], vl[hi_m], vc[hi_m]
        ach_hi_frac = float(np.mean(hc <= 0.14))
        luma_rel = np.clip((hl - p85) / max(0.02, p99 - p85), 0.0, 1.0)
        w_hi = np.exp(-((hc / 0.14) ** 2)) * (0.35 + 0.65 * luma_rel)
        w_hi_sum = float(np.sum(w_hi))
        if w_hi_sum > 1e-4:
            hi_r = float(np.sum(hr * w_hi) / w_hi_sum)
            hi_g = float(np.sum(hg * w_hi) / w_hi_sum)
            hi_b = float(np.sum(hb * w_hi) / w_hi_sum)
            hi_luma = float(np.sum(hl * w_hi) / w_hi_sum)
        else:
            hi_r, hi_g, hi_b = float(np.mean(hr)), float(np.mean(hg)), float(np.mean(hb))
            hi_luma = float(np.mean(hl))
    else:
        hi_r, hi_g, hi_b = mid_r, mid_g, mid_b
        hi_luma = mid_luma
        ach_hi_frac = 0.20

    # Neutral-Weighted Zone (18%–82%) hỗ trợ kiểm chứng nền trung tính
    p18, p82 = np.percentile(vl, [18.0, 82.0])
    nz_m = (vl >= p18) & (vl <= p82)
    if int(np.sum(nz_m)) > 50:
        zr, zg, zb, zl, zc = vr[nz_m], vg[nz_m], vb[nz_m], vl[nz_m], vc[nz_m]
        w = np.exp(-((zc / 0.16) ** 2))
        w_sum = float(np.sum(w))
        if w_sum > 1e-4:
            neut_r = float(np.sum(zr * w) / w_sum)
            neut_g = float(np.sum(zg * w) / w_sum)
            neut_b = float(np.sum(zb * w) / w_sum)
        else:
            neut_r, neut_g, neut_b = mid_r, mid_g, mid_b
    else:
        neut_r, neut_g, neut_b = mid_r, mid_g, mid_b

    mean_luma = float(np.mean(luma))
    p25_luma = float(np.percentile(luma, 25.0))
    p50_luma = float(np.percentile(luma, 50.0))
    p75_luma = float(np.percentile(luma, 75.0))
    p90_luma = float(np.percentile(luma, 90.0))
    # Mật độ sáng thân ảnh (Body Brightness Density) tập trung vào P25, P50, Midtone, P75:
    # Không để bầu trời ngược sáng (P90) đánh lừa làm tối phần chủ thể/bờ biển như ở Shot 2 và Shot 6!
    brightness_density = float(0.20 * p25_luma + 0.35 * p50_luma + 0.30 * mid_luma + 0.15 * p75_luma)

    return FrameStats(
        mean_r=mean_r, mean_g=mean_g, mean_b=mean_b,
        mid_r=mid_r, mid_g=mid_g, mid_b=mid_b,
        hi_r=hi_r, hi_g=hi_g, hi_b=hi_b,
        neut_r=neut_r, neut_g=neut_g, neut_b=neut_b,
        mean_luma=mean_luma,
        p02_luma=p05_worst,
        p98_luma=p995_worst,
        mid_luma=mid_luma,
        hi_luma=hi_luma,
        p25_luma=p25_luma,
        p50_luma=p50_luma,
        p75_luma=p75_luma,
        p90_luma=p90_luma,
        brightness_density=brightness_density,
        ach_mid_frac=ach_mid_frac,
        mod_mid_frac=mod_mid_frac,
        ach_hi_frac=ach_hi_frac,
        aqua_green_frac=aqua_green_frac,
        deep_blue_frac=deep_blue_frac,
        raw_mid_r=raw_mid_r,
        raw_mid_g=raw_mid_g,
        raw_mid_b=raw_mid_b,
        pct_hi=pct_hi_worst,
        pct_lo=pct_lo_worst,
        frames_sampled=n_chunks,
    )


def _temp_tint_to_cdl_offset(temp_adj: float, tint_adj: float) -> Tuple[float, float, float]:
    """Chuyển đổi Temp/Tint (-50..+50) sang dịch chuyển kênh RGB (CDL offset zero-centered)."""
    tn = float(temp_adj) / 50.0
    ti = float(tint_adj) / 50.0
    # Temp > 0 (Ấm): +R, -B | Tint < 0 (Bớt Green / Thêm Magenta nhẹ) hoặc ngược lại theo trục chuẩn
    or_ = tn * 0.055 - ti * 0.020
    og_ = ti * 0.040
    ob_ = -tn * 0.055 - ti * 0.020
    avg_o = (or_ + og_ + ob_) / 3.0
    return (or_ - avg_o, og_ - avg_o, ob_ - avg_o)


def _measure_normalized_wb_errors(
    stats: FrameStats,
    anchor_stats: Optional[FrameStats] = None,
) -> Tuple[float, float, float]:
    """
    Bước #2: Tính lỗi màu chuẩn hoá theo độ sáng Yw (vùng Near-White W 85–99%) và Ym (vùng Midtone M):
        tint_err = (Gw - (Rw + Bw)/2) / Yw
        temp_err = (Rm - Bm) / Ym
      - Cross-check giữa Near-White W và Midtone M:
        + Nếu vùng Near-White W (nhà trắng, thuyền trắng ở Shot 8, Shot 31, Shot 2) đã trung tính/ấm
          (`temp_err_w >= -0.015`) trong khi Midtone M âm do biển/hồ xanh (`temp_err_m < 0`), neo 75% theo W
          và kẹp đóng góp của M ở -0.020 để không kéo ấm giả tạo.
        + Nếu cảnh núi đá vôi/làng cổ trong bóng râm mát (Shot 18: `mod_mid_frac > 0.65`, `p50 < 0.36`, `mean_b - mean_r > 0.020`),
          đo trực tiếp độ lệch lạnh & xanh lá trên toàn khối đá Midtone + toàn khung để bù ấm & khử xanh chuẩn xác.
        + Với Tint: chỉ chỉnh khi cả W và M đồng thuận chiều lệch hoặc giảm chấn mạnh khi `aqua_green_frac > 0.45` (nước hồ xanh ngọc).
    Trả về (temp_err, tint_err, hi_conf).
    """
    ref = anchor_stats if anchor_stats is not None else stats
    yw = max(0.05, float(stats.hi_luma))
    ym = max(0.05, float(stats.mid_luma))
    mean_y = max(0.05, float(stats.mean_luma))

    hi_spread = (max(stats.hi_r, stats.hi_g, stats.hi_b) - min(stats.hi_r, stats.hi_g, stats.hi_b)) / yw
    hi_conf = _clamp(1.0 - (hi_spread - 0.03) / 0.14, 0.0, 1.0)

    temp_err_w = (stats.hi_r - stats.hi_b) / yw
    temp_err_m = (stats.mid_r - stats.mid_b) / ym

    mod_mid_frac = float(getattr(ref, "mod_mid_frac", 0.50))
    ach_hi_frac = float(getattr(ref, "ach_hi_frac", 0.20))
    aqua_green_frac = float(getattr(ref, "aqua_green_frac", 0.20))
    deep_blue_frac = float(getattr(ref, "deep_blue_frac", 0.20))
    p50_ref = float(getattr(ref, "p50_luma", 0.42))

    is_shaded_rock_scene = (
        (mod_mid_frac > 0.65)
        and (p50_ref < 0.36)
        and ((float(ref.mean_b) - float(ref.mean_r)) > 0.020)
    )

    ref_temp_err_w = (float(ref.hi_r) - float(ref.hi_b)) / max(0.05, float(ref.hi_luma))
    ref_temp_err_m = (float(ref.mid_r) - float(ref.mid_b)) / max(0.05, float(ref.mid_luma))

    if is_shaded_rock_scene:
        raw_mid_r = float(getattr(stats, "raw_mid_r", stats.mid_r))
        raw_mid_b = float(getattr(stats, "raw_mid_b", stats.mid_b))
        raw_mid_temp_err = (raw_mid_r - raw_mid_b) / ym
        global_temp_err = (float(stats.mean_r) - float(stats.mean_b)) / mean_y
        temp_err = 0.50 * raw_mid_temp_err + 0.50 * global_temp_err
    elif ref_temp_err_w >= -0.015 and ref_temp_err_m < 0.0:
        # Vùng trắng W đã trung tính/ấm còn Midtone là biển/hồ xanh (Shot 8, Shot 31, Shot 2)
        temp_err = 0.75 * temp_err_w + 0.25 * max(temp_err_m, -0.020)
    else:
        w_wt = _clamp(ach_hi_frac / 0.15, 0.25, 0.65)
        temp_err = w_wt * temp_err_w + (1.0 - w_wt) * temp_err_m
        if ref_temp_err_m < 0.0 and (aqua_green_frac > 0.50 or deep_blue_frac > 0.45) and mod_mid_frac < 0.60:
            water_damp = _clamp(1.0 - 0.70 * max(aqua_green_frac, deep_blue_frac), 0.25, 1.0)
            temp_err *= water_damp

    # Bù tự nhiên Planckian Daylight Locus cho cảnh trời/biển lạnh (B > R tự nhiên có G cao hơn (R+B)/2 khoảng 22%*(B-R))
    cool_w = max(0.0, stats.hi_b - stats.hi_r)
    raw_gw_diff = stats.hi_g - 0.5 * (stats.hi_r + stats.hi_b)
    if raw_gw_diff > 0.0:
        raw_gw_diff = max(0.0, raw_gw_diff - 0.22 * cool_w)
    tint_err_w = raw_gw_diff / yw

    cool_m = max(0.0, stats.mid_b - stats.mid_r)
    raw_gm_diff = stats.mid_g - 0.5 * (stats.mid_r + stats.mid_b)
    if raw_gm_diff > 0.0:
        raw_gm_diff = max(0.0, raw_gm_diff - 0.22 * cool_m)
    tint_err_m = raw_gm_diff / ym

    if is_shaded_rock_scene:
        raw_mid_r = float(getattr(stats, "raw_mid_r", stats.mid_r))
        raw_mid_g = float(getattr(stats, "raw_mid_g", stats.mid_g))
        raw_mid_b = float(getattr(stats, "raw_mid_b", stats.mid_b))
        global_tint_err = (float(stats.mean_g) - 0.5 * (float(stats.mean_r) + float(stats.mean_b))) / mean_y
        raw_mid_tint_err = (raw_mid_g - 0.5 * (raw_mid_r + raw_mid_b)) / ym
        tint_err = 0.55 * global_tint_err + 0.45 * raw_mid_tint_err
    else:
        if tint_err_w * tint_err_m <= 0.0:
            tint_err = 0.25 * (tint_err_w + tint_err_m)
        else:
            sign_t = 1.0 if tint_err_w >= 0.0 else -1.0
            tint_err = sign_t * min(abs(tint_err_w), abs(tint_err_m))
        if tint_err > 0.0 and aqua_green_frac > 0.45:
            tint_err *= _clamp(1.0 - (aqua_green_frac - 0.35) * 1.4, 0.15, 1.0)

    return temp_err, tint_err, hi_conf


def compute_wb(
    pre_stats: FrameStats,
    post_lut_stats: Optional[FrameStats] = None,
    rgb_samples: Optional[np.ndarray] = None,
    max_iterations: int = 2,
) -> WBResult:
    """
    Bước #1, #2, #3, #4:
      - Tính lỗi màu chuẩn hoá theo độ sáng:
          tint_err = (Gw - (Rw + Bw)/2) / Yw
          temp_err = (Rm - Bm) / Ym
      - Soft-threshold thay cho if/else:
          shrink(e, T) = sign(e) * max(|e| - T, 0)
          Tint = -shrink(tint_err, T_tint) / K_tint
          Temp = -g * shrink(temp_err, T_temp) / K_temp   (g = 0.55 nếu ấm, 0.85 nếu lạnh)
      - Vòng kín (Closed-Loop tối đa 2 vòng):
          Áp WB vòng 1 lên mẫu pixel -> đo phần dư so với độ dịch CDL vật lý -> tinh chỉnh mượt.
    """
    temp_err_0, tint_err_0, hi_conf = _measure_normalized_wb_errors(pre_stats, anchor_stats=pre_stats)

    if abs(temp_err_0) < T_TEMP:
        tone = "neutral"
    elif temp_err_0 > 0.0:
        tone = "warm"
    else:
        tone = "cool"
    imbalance = _clamp(abs(temp_err_0) * 1.8, 0.0, 1.0)

    # Vòng 1: Tính Temp_1, Tint_1 bằng Soft-threshold shrink(e, T)
    g_1 = 0.55 if temp_err_0 > 0.0 else 0.85
    sh_temp_0 = _shrink(temp_err_0, T_TEMP)
    sh_tint_0 = _shrink(tint_err_0, T_TINT)
    temp_total = _clamp(-g_1 * sh_temp_0 / K_TEMP, -9.0, 9.0)
    tint_total = _clamp(-sh_tint_0 / K_TINT, -4.5, 4.5)

    # Độ dịch kỳ vọng theo đúng độ nhạy vật lý của CDL offset (_temp_tint_to_cdl_offset)
    ym_ref = max(0.18, float(pre_stats.mid_luma))
    yw_ref = max(0.25, float(pre_stats.hi_luma))
    cdl_slope_temp = 0.0022 / ym_ref
    cdl_slope_tint = 0.0012 / yw_ref
    expected_temp_after_wb = temp_err_0 + temp_total * cdl_slope_temp
    expected_tint_after_wb = tint_err_0 + tint_total * cdl_slope_tint

    temp_err_res = expected_temp_after_wb
    tint_err_res = expected_tint_after_wb
    iters_done = 1

    # Bước #4: Vòng kín (Closed-Loop tối đa 2 vòng) trên mẫu pixel thực tế
    if rgb_samples is not None and len(rgb_samples) > 100 and max_iterations >= 2:
        for _it in range(1, max_iterations):
            or_, og_, ob_ = _temp_tint_to_cdl_offset(temp_total, tint_total)
            wb_off = np.array([or_, og_, ob_], dtype=np.float32)
            px_iter = np.clip(rgb_samples + wb_off, 0.0, 1.0)
            st_iter = compute_frame_stats(px_iter, num_frames_hint=pre_stats.frames_sampled)
            temp_err_meas, tint_err_meas, _ = _measure_normalized_wb_errors(st_iter, anchor_stats=pre_stats)

            # Sai số dư phi tuyến thực tế so với độ dịch CDL kỳ vọng
            temp_err_res = temp_err_meas - expected_temp_after_wb
            tint_err_res = tint_err_meas - expected_tint_after_wb

            d_temp = _clamp(-_shrink(temp_err_res, T_TEMP * 0.5) / K_TEMP, -1.5, 1.5)
            d_tint = _clamp(-_shrink(tint_err_res, T_TINT * 0.5) / K_TINT, -0.8, 0.8)

            temp_total = _clamp(temp_total + 0.50 * d_temp, -9.0, 9.0)
            tint_total = _clamp(tint_total + 0.50 * d_tint, -4.5, 4.5)
            iters_done += 1
            if abs(d_temp) < 0.20 and abs(d_tint) < 0.20:
                break

    or_f, og_f, ob_f = _temp_tint_to_cdl_offset(temp_total, tint_total)

    return WBResult(
        temp_adj=round(temp_total, 2),
        tint_adj=round(tint_total, 2),
        tone=tone,
        imbalance=round(imbalance, 3),
        hi_confidence=round(hi_conf, 3),
        cdl_offset_r=round(or_f, 6),
        cdl_offset_g=round(og_f, 6),
        cdl_offset_b=round(ob_f, 6),
        temp_err_init=round(temp_err_0, 4),
        tint_err_init=round(tint_err_0, 4),
        temp_err_residual=round(temp_err_res, 4),
        tint_err_residual=round(tint_err_res, 4),
        iterations=iters_done,
    )


def compute_post_wb_exposure(
    wb_px: np.ndarray,
    wb_stats: FrameStats,
    highlight_ceil_10bit: int = HIGHLIGHT_CEIL_10BIT,
) -> Tuple[ExposureResult, np.ndarray]:
    """
    Bước #5: Cân bằng Mật Độ Sáng Thân Ảnh (Body Brightness Density Equalization) tính SAU khi Temp/Tint xong:
      - Đưa Midtone Ym về chuẩn 0.391 (400/1023) và mật độ sáng thân ảnh về 0.395.
      - Source có điều kiện sáng vừa phải (P50 >= 0.34, Ym trong vùng 0.35..0.44):
        Áp dụng vùng đệm mềm (soft deadzone) và hệ số giảm chấn để giữ tương phản tự nhiên,
        KHÔNG đẩy dư brightness/contrast gây cháy sáng.
      - Khóa chặt trần Highlight P99.5 <= 960/1023 (0.9384): mọi mức nâng exposure đều bị giới hạn
        bởi biên độ an toàn tới trần 960/1023. Riêng cảnh ngược sáng thực sự (P50 < 0.30, P25 < 0.22,
        nhưng P90 > 0.80) được cứu sáng chủ thể qua kênh `shadow` kết hợp nén `white` âm để P99.5 vẫn <= 960/1023.
    """
    ym = float(wb_stats.mid_luma)
    p25 = float(getattr(wb_stats, "p25_luma", max(0.05, ym - 0.10)))
    p50 = float(getattr(wb_stats, "p50_luma", ym))
    p75 = float(getattr(wb_stats, "p75_luma", ym + 0.10))
    p90 = float(getattr(wb_stats, "p90_luma", ym + 0.22))
    body_density = float(getattr(wb_stats, "brightness_density", 0.20 * p25 + 0.35 * p50 + 0.30 * ym + 0.15 * p75))
    p995 = float(wb_stats.p98_luma)
    abs_max = float(np.max(wb_px))
    ceil_norm = float(highlight_ceil_10bit) / 1023.0

    delta_y = 0.55 * (TARGET_BRIGHTNESS_DENSITY - body_density) + 0.45 * (TARGET_MIDTONE_LUMA - ym)
    # Cảnh thiếu vùng sáng trên (P90 < 0.71, P99.5 < 0.89 như Shot 2) dù P50 ~ 0.40 vẫn bị tối tổng thể nếu không bù nhẹ
    upper_body_deficit = max(0.0, 0.72 - p90) * 0.65 if (p995 < 0.89 and p50 < 0.425) else 0.0
    eff_delta_y = delta_y + upper_body_deficit

    is_genuinely_underexposed = (p50 < 0.35) or (ym < 0.355) or (p25 < 0.305 and p90 < 0.70)
    is_backlit = (p50 < 0.30 and p25 < 0.21) and (p90 > 0.80 or p995 > 0.90)

    if eff_delta_y >= 0.0:
        if is_genuinely_underexposed:
            raw_exp = _clamp(eff_delta_y / K_EXP, 0.0, E_MAX)
        else:
            # Source có điều kiện sáng vừa phải và dải sáng trên đã đủ (P90 >= 0.70): giảm chấn mạnh để không đẩy dư sáng
            eff_delta = _shrink(eff_delta_y, 0.010) * 0.55
            raw_exp = _clamp(eff_delta / K_EXP, 0.0, 0.040)

        # Khóa chặt trần Highlight 960/1023 (0.9384)
        hl_headroom = max(0.0, ceil_norm - p995)
        if is_backlit:
            # Cảnh ngược sáng (như Shot 6): cho phép nâng thân ảnh vừa phải kết hợp shadow, phần đỉnh trời được nén bởi white âm
            exp_offset = min(max(raw_exp * 0.65, 0.055), 0.075)
        elif is_genuinely_underexposed and p90 < 0.72:
            # Cảnh thiếu sáng toàn cục (P90 thấp): giới hạn bởi biên độ tới ceil_norm
            broad_peak = 0.45 * p90 + 0.55 * p995
            exp_offset = min(raw_exp, max(0.0, ceil_norm - broad_peak))
        else:
            # Source sáng vừa phải: tuyệt đối không vượt trần ceil_norm (960/1023)
            exp_offset = min(raw_exp, hl_headroom)
    else:
        # Cảnh dư sáng hoặc đỉnh sáng vượt trần 960/1023
        over_ceil = max(0.0, p995 - ceil_norm)
        if p50 > 0.435 and p25 > 0.325:
            exp_offset = _clamp(eff_delta_y / 1.85 - over_ceil * 0.45, -0.055, 0.0)
        elif over_ceil > 0.005:
            exp_offset = _clamp(eff_delta_y / 2.60 - over_ceil * 0.55, -0.040, 0.0)
        else:
            exp_offset = _clamp(_shrink(eff_delta_y, 0.012) / 3.20, -0.020, 0.0)

    # Closed-Loop Post-Boost MaxRGB Ceiling Guard: chặn đẩy sáng làm cháy kênh RGB ở cảnh ấm/đèn vàng
    if exp_offset > 0.004 and wb_px is not None and wb_px.size > 0:
        _clip_pre = float(np.mean(np.max(wb_px, axis=-1) > 0.94))
        _clip_post = float(np.mean(np.max(np.clip(wb_px + exp_offset, 0.0, 1.0), axis=-1) > 0.94))
        _ceil_clip = max(0.065, _clip_pre + 0.025)
        if _clip_post > _ceil_clip and (_clip_post - _clip_pre) > 0.025:
            _lo, _hi = 0.0, float(exp_offset)
            for _ in range(10):
                _mid = 0.5 * (_lo + _hi)
                if float(np.mean(np.max(np.clip(wb_px + _mid, 0.0, 1.0), axis=-1) > 0.94)) > _ceil_clip:
                    _hi = _mid
                else:
                    _lo = _mid
            exp_offset = _lo

    # Chuyển đổi exposure_offset sang hệ số gain tương đương quanh midtone để tương thích pipeline
    equiv_gain = _clamp(1.0 + (exp_offset / max(0.25, ym)), 0.78, 1.36)
    exp_px = np.clip(wb_px + exp_offset, 0.0, 1.0)

    needs_boost = exp_offset > 0.004
    needs_cut = exp_offset < -0.004
    if not (needs_boost or needs_cut):
        exp_offset = 0.0
        equiv_gain = 1.0
        exp_px = wb_px

    return (
        ExposureResult(
            max_hi=round(p995, 4),
            abs_max=round(abs_max, 4),
            gain=round(equiv_gain, 4),
            needs_boost=needs_boost,
            needs_cut=needs_cut,
            exposure_offset=round(exp_offset, 4),
            post_wb_ym=round(ym, 4),
        ),
        exp_px,
    )


def analyze_hilo(
    pre_rgb: np.ndarray,
    pre_stats: FrameStats,
    wb: WBResult,
    shadow_floor_10bit: int = DAY_SHADOW_FLOOR_10BIT,
    highlight_ceil_10bit: int = HIGHLIGHT_CEIL_10BIT,
    exp_px: Optional[np.ndarray] = None,
) -> Tuple[HiLoResult, np.ndarray]:
    """
    Bước #6: LUT thích ứng (Adaptive LUT Intensity) & Kiểm soát biên Highlight / Shadow không chồng chéo:
        i_hi = clamp((pct_hi - 0.2) / 1.8, 0, 1)
        i_lo = clamp((pct_lo - 0.2) / 1.8, 0, 1)
        Intensity = max(i_hi, i_lo)
    Highlights/Shadows chỉ dùng khi Intensity ≈ 0 và nén nhẹ, không chồng với LUT ở cùng một đầu!
    """
    wb_offset = np.array([wb.cdl_offset_r, wb.cdl_offset_g, wb.cdl_offset_b], dtype=np.float32)
    wb_px = np.clip(pre_rgb + wb_offset, 0.0, 1.0)
    work_px = exp_px if exp_px is not None else wb_px

    ceil_n = float(highlight_ceil_10bit) / 1023.0
    floor_n = float(shadow_floor_10bit) / 1023.0

    work_stats = compute_frame_stats(
        work_px,
        num_frames_hint=pre_stats.frames_sampled,
        floor_norm=floor_n,
        ceil_norm=ceil_n,
    )

    pre_hi_luma = float(pre_stats.p98_luma)
    post_hi_luma = float(work_stats.p98_luma)
    shad_floor_luma = float(work_stats.p02_luma)

    # Bước #6: Tính i_hi, i_lo và Intensity = max(i_hi, i_lo)
    # pct_hi: % pixel vượt vùng 0.88 (cần LUT roll-off highlight)
    # pct_lo: % pixel thấp hơn hoặc tiệm cận sàn floor_n (cần LUT neo shadow)
    work_luma = 0.2126 * work_px[:, 0] + 0.7152 * work_px[:, 1] + 0.0722 * work_px[:, 2]
    pct_hi = float(np.mean((work_px[:, 0] >= 0.88) | (work_px[:, 1] >= 0.88) | (work_px[:, 2] >= 0.88)) * 100.0)
    pct_lo = float(np.mean(work_luma <= (floor_n + 0.02)) * 100.0)

    i_hi = _clamp((pct_hi - 0.2) / 1.8, 0.0, 1.0)
    i_lo = _clamp((pct_lo - 0.2) / 1.8, 0.0, 1.0)
    adaptive_intensity = max(i_hi, i_lo)

    hi_clipped = pct_hi > 1.0
    hi_compressed = post_hi_luma > ceil_n

    # Nguyên tắc #6: Highlights/Shadows chỉ dùng khi Intensity ≈ 0 và nén nhẹ, KHÔNG chồng với LUT ở cùng một đầu!
    gain_r = gain_g = gain_b = 1.0
    if post_hi_luma > ceil_n and i_hi < 0.25:
        # Chỉ nén nhẹ gain khi i_hi thấp; không đẩy gain > 1.0
        non_overlap_w = 1.0 - i_hi
        raw_gf = _clamp(ceil_n / max(post_hi_luma, 0.01), 0.85, 1.0)
        gf = 1.0 - non_overlap_w * (1.0 - raw_gf)
        gain_r = gain_g = gain_b = round(gf, 4)

    lift_r = lift_g = lift_b = 0.0
    shadow_anchored = False
    if shad_floor_luma < floor_n:
        # Bù nhẹ phần thiếu hụt để đạt sàn 128/1023 ban ngày mà không chồng lặp với phần nâng 64/1023 của LUT
        lut_shadow_lift = (64.0 / 1023.0) * adaptive_intensity
        eff_shad = shad_floor_luma + lut_shadow_lift * (1.0 - shad_floor_luma)
        deficit = floor_n - eff_shad
        if deficit > 0.003:
            uniform_lift = _clamp(deficit * 0.65, 0.0, 0.065)
            lift_r = lift_g = lift_b = round(uniform_lift, 5)
            shadow_anchored = True

    hilo = HiLoResult(
        gain_r=gain_r,
        gain_g=gain_g,
        gain_b=gain_b,
        lift_r=lift_r,
        lift_g=lift_g,
        lift_b=lift_b,
        highlight_compressed=bool(hi_compressed),
        highlight_clipped=bool(hi_clipped),
        shadow_anchored=bool(shadow_anchored),
        pre_hi_luma=round(pre_hi_luma, 4),
        post_hi_luma=round(post_hi_luma, 4),
        shadow_floor_luma=round(shad_floor_luma, 4),
        target_floor_norm=round(floor_n, 6),
        target_ceil_norm=round(ceil_n, 6),
        i_hi=round(i_hi, 4),
        i_lo=round(i_lo, 4),
        adaptive_lut_intensity=round(adaptive_intensity, 4),
    )
    return hilo, wb_px


def analyze_exposure(
    mid_px: np.ndarray,
    highlight_ceil_10bit: int = HIGHLIGHT_CEIL_10BIT,
) -> ExposureResult:
    """Hàm tương thích ngược: đo Exposure theo mục tiêu Ym = 0.391 và trần 960/1023."""
    st = compute_frame_stats(mid_px)
    expo, _ = compute_post_wb_exposure(mid_px, st, highlight_ceil_10bit=highlight_ceil_10bit)
    return expo


def determine_lift_offset(wb: WBResult, hilo: HiLoResult, expo_gain: float) -> Tuple[float, str]:
    """Conditional Lift Style (6 kịch bản màu thông minh, không làm sập sàn 128 ban ngày)."""
    tone = wb.tone.upper()
    temp = wb.temp_adj
    imb = wb.imbalance
    comp = hilo.highlight_compressed
    sh_floor = hilo.shadow_floor_luma

    if expo_gain > 1.05:
        return 0.00, "underexposed"
    if tone == "WARM" and temp < -7.0 and imb > 0.45 and comp and sh_floor > 0.05 and expo_gain < 1.06:
        return -0.025, "golden_sunset"
    if tone == "WARM" and temp < -6.0 and imb > 0.30 and comp and expo_gain < 1.06:
        return -0.015, "afternoon"
    if tone == "WARM" and temp < -7.0 and (not comp) and sh_floor > 0.08 and expo_gain < 1.04:
        return -0.010, "flat_warm"
    if tone == "COOL" and comp and sh_floor > 0.20:
        return -0.015, "cool_bright"
    return 0.00, "default"


def _apply_full_pipeline_to_rgb(
    rgb: np.ndarray,
    wb: WBResult,
    hilo: HiLoResult,
    lift_offset: float,
    expo_gain: float,
    lut_data: Optional[Tuple[int, np.ndarray]],
    floor_norm: float,
    ceil_norm: float,
    exposure_offset: Optional[float] = None,
) -> np.ndarray:
    """
    Áp dụng toàn bộ chuỗi AutoGrade v2 lên mảng RGB (N, 3) trong miền [0, 1]:
      1. Cân bằng trắng vòng kín (WB offset)
      2. Exposure sau WB (đưa Ym về 0.391)
      3. Adaptive 3D LUT (pha theo cường độ thích ứng i_hi / i_lo và nén đỉnh S-curve của LUT về <= ceil_norm)
      4. Bù nhẹ HiLo (chỉ khi không chồng chéo với LUT) + Hermite Soft-Limiter (128 – 960).
    """
    wb_off = np.array([wb.cdl_offset_r, wb.cdl_offset_g, wb.cdl_offset_b], dtype=np.float32)
    x = np.clip(rgb + wb_off, 0.0, 1.0)

    # Bước #5: Áp Exposure SAU khi Temp/Tint xong
    if exposure_offset is not None:
        if abs(exposure_offset) > 1e-4:
            x = np.clip(x + float(exposure_offset), 0.0, 1.0)
    elif abs(expo_gain - 1.0) > 0.005:
        x = np.clip(x * float(expo_gain), 0.0, 1.0)

    # Bước #6: Áp LUT thích ứng, đồng thời kẹp phần boost highlight quá đà của LUTTEST10 ở vùng > 0.60
    if lut_data is not None:
        lut_size, lut_table = lut_data
        lut_px = apply_trilinear_lut(x, lut_size, lut_table)
        # Ngăn LUTTEST10 đẩy vùng highlight (0.55..0.90) vọt lên quá sáng:
        # Giữ nguyên màu sắc (Chroma) của LUTTEST10 nhưng giảm 55% phần luma boost dương của LUT ở vùng sáng > 0.50
        y_in = 0.2126 * x[:, 0:1] + 0.7152 * x[:, 1:2] + 0.0722 * x[:, 2:3]
        y_lut = 0.2126 * lut_px[:, 0:1] + 0.7152 * lut_px[:, 1:2] + 0.0722 * lut_px[:, 2:3]
        hi_boost = np.maximum(0.0, y_lut - y_in)
        hi_weight = np.clip((y_in - 0.45) / 0.45, 0.0, 1.0)
        damped_y = y_lut - 0.55 * hi_weight * hi_boost
        scale_y = damped_y / np.maximum(1e-4, y_lut)
        lut_px = np.clip(lut_px * scale_y, 0.0, 1.0)

        # Pha theo cường độ LUT thích ứng (giữ tối thiểu 0.35 cho màu sắc LUT nền, tối đa theo max(i_hi, i_lo))
        eff_i = max(0.35, float(getattr(hilo, "adaptive_lut_intensity", 0.85)))
        x = x + eff_i * (lut_px - x)

    gains = np.array([hilo.gain_r, hilo.gain_g, hilo.gain_b], dtype=np.float32)
    lifts = np.array([
        hilo.lift_r + lift_offset,
        hilo.lift_g + lift_offset,
        hilo.lift_b + lift_offset,
    ], dtype=np.float32)
    x = np.clip(x * gains + lifts * (1.0 - x), 0.0, 1.0)

    x = apply_hermite_soft_limiter(x, floor_norm=floor_norm, ceil_norm=ceil_norm)
    return np.clip(x, floor_norm, ceil_norm)


def write_combined_cube_file(
    out_cube_path: Path,
    wb: WBResult,
    hilo: HiLoResult,
    lift_offset: float,
    expo_gain: float,
    lut_data: Optional[Tuple[int, np.ndarray]],
    floor_norm: float,
    ceil_norm: float,
    cube_size: int = 33,
    exposure_offset: Optional[float] = None,
) -> str:
    """Xuất file .cube 3D LUT tổng hợp cho từng clip."""
    try:
        out_cube_path.parent.mkdir(parents=True, exist_ok=True)
        grid = np.linspace(0.0, 1.0, cube_size, dtype=np.float32)
        b_g, g_g, r_g = np.meshgrid(grid, grid, grid, indexing="ij")
        id_pts = np.stack([r_g.ravel(), g_g.ravel(), b_g.ravel()], axis=-1)

        graded_pts = _apply_full_pipeline_to_rgb(
            id_pts, wb, hilo, lift_offset, expo_gain, lut_data, floor_norm, ceil_norm, exposure_offset=exposure_offset
        )

        lines = [
            f"# Created by Tho Dung AutoGrade v2 (Range Limiter {int(round(floor_norm*1023))}-{int(round(ceil_norm*1023))})",
            f"LUT_3D_SIZE {cube_size}",
            "DOMAIN_MIN 0.0 0.0 0.0",
            "DOMAIN_MAX 1.0 1.0 1.0",
        ]
        for pt in graded_pts:
            lines.append(f"{pt[0]:.6f} {pt[1]:.6f} {pt[2]:.6f}")
        out_cube_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(out_cube_path)
    except Exception:
        return ""


def apply_capcut_lumihub_to_rgb(
    rgb: np.ndarray,
    lumihub: Dict[str, Any],
) -> np.ndarray:
    """
    Mô phỏng chính xác hàm truyền (Transfer Function) của bộ lọc LumiHub v2/v3
    (`effect_id: 7501974767453474064`) + HSL 6-8 màu trên Monitor của CapCut PC 9.x:
      - Đầu vào: `rgb` dạng (N, 3) trong miền [0.0, 1.0] (Rec.709).
      - Các thanh trượt LumiHub (`brightness`, `contrast`, `saturation`, `temperature`, `tone`,
        `white`, `black`, `shadow`) có giá trị chuẩn hoá `[-0.5, +0.5]` ứng với `-50 .. +50` trên UI CapCut.
      - Hàm này được dùng chung cho:
          1) Vòng lặp kiểm chứng Ceiling (960/1023) & Floor (128/1023) trong `_map_autograde_to_capcut_lumihub`.
          2) Bộ kết xuất 3D LUT `.cube` của Render Engine (`_write_segment_grade_cube_lut`) để đảm bảo
             file MP4 xuất ra khớp 1:1 với Monitor của CapCut về cả ánh sáng lẫn màu sắc.
    """
    x = np.array(rgb, dtype=np.float32, copy=True)
    orig_shape = x.shape
    x = x.reshape(-1, 3)

    brightness = float(lumihub.get("brightness") or 0.0)
    contrast = float(lumihub.get("contrast") or 0.0)
    saturation = float(lumihub.get("saturation") or 0.0)
    temperature = float(lumihub.get("temperature") or 0.0)
    tone = float(lumihub.get("tone") or lumihub.get("tint") or 0.0)
    white = float(lumihub.get("white") or 0.0)
    black = float(lumihub.get("black") or 0.0)
    shadow = float(lumihub.get("shadow") or 0.0)
    hsl_list = lumihub.get("hsl") or []

    # 1. White Balance LumiHub v3 (Temperature & Tone giữ bảo toàn Luma Rec.709 để không làm lệch độ sáng)
    if abs(temperature) > 1e-4 or abs(tone) > 1e-4:
        # Trọng số bell-curve bảo vệ điểm đen tuyệt đối (0.0) và điểm trắng tinh khiết (1.0)
        wb_w = 0.25 + 0.75 * (1.0 - (2.0 * x - 1.0) ** 2)
        dr = (temperature * 0.26 + tone * 0.11) * wb_w[:, 0]
        dg = (-tone * 0.15) * wb_w[:, 1]
        db = (-temperature * 0.26 + tone * 0.11) * wb_w[:, 2]
        # Khử độ lệch luma do dịch chuyển kênh màu để giữ nguyên độ sáng gốc
        dy_wb = 0.2126 * dr + 0.7152 * dg + 0.0722 * db
        x[:, 0] = x[:, 0] + (dr - dy_wb)
        x[:, 1] = x[:, 1] + (dg - dy_wb)
        x[:, 2] = x[:, 2] + (db - dy_wb)
        x = np.clip(x, 0.0, 1.0)

    # 2. Brightness v2 (Nâng/hạ mượt tập trung vào vùng Midtone, nén biên mềm ở 0 và 1)
    if abs(brightness) > 1e-4:
        br_curve = 0.42 * (0.32 + 0.68 * 4.0 * x * (1.0 - x))
        x = np.clip(x + brightness * br_curve, 0.0, 1.0)

    # 3. Shadow v3 & Black (Tác động chọn lọc vào vùng tối và chân shadow)
    if abs(shadow) > 1e-4:
        y_cur = 0.2126 * x[:, 0:1] + 0.7152 * x[:, 1:2] + 0.0722 * x[:, 2:3]
        sh_w = (np.clip(1.0 - y_cur / 0.68, 0.0, 1.0) ** 1.65) * 0.44
        x = np.clip(x + shadow * sh_w, 0.0, 1.0)

    if abs(black) > 1e-4:
        y_cur = 0.2126 * x[:, 0:1] + 0.7152 * x[:, 1:2] + 0.0722 * x[:, 2:3]
        blk_w = (np.clip(1.0 - y_cur / 0.42, 0.0, 1.0) ** 2.1) * 0.38
        x = np.clip(x + black * blk_w, 0.0, 1.0)

    # 4. White (Highlight shoulder control — nén hoặc mở vùng sáng trên > 0.35)
    if abs(white) > 1e-4:
        y_cur = 0.2126 * x[:, 0:1] + 0.7152 * x[:, 1:2] + 0.0722 * x[:, 2:3]
        hi_w = (np.clip((y_cur - 0.32) / 0.68, 0.0, 1.0) ** 1.55) * 0.48
        x = np.clip(x + white * hi_w, 0.0, 1.0)

    # 5. Contrast v3 (Xoay mềm quanh điểm tựa mid-grey 0.435, không cắt gắt hai đầu)
    if abs(contrast) > 1e-4:
        pivot = 0.435
        c_slope = max(0.65, min(1.45, 1.0 + contrast * 0.65))
        # Giảm dần hiệu ứng contrast ở sát 0 và 1 để tránh cháy sáng hoặc sập đen
        edge_guard = 0.35 + 0.65 * 4.0 * x * (1.0 - x)
        x_contr = (x - pivot) * c_slope + pivot
        x = np.clip(x + edge_guard * (x_contr - x), 0.0, 1.0)

    # 6. Bảng HSL 8 kênh màu chuẩn CapCut PC 9.x (type 1..8: Red, Orange, Yellow, Green, Cyan, Blue, Purple, Magenta)
    if hsl_list:
        # Tâm góc Hue (độ 0..360) của 8 kênh màu trong CapCut LumiHub
        hue_centers = {
            1: 0.0,     # Red
            2: 28.0,    # Orange
            3: 56.0,    # Yellow
            4: 120.0,   # Green
            5: 182.0,   # Cyan / Aqua
            6: 222.0,   # Blue
            7: 275.0,   # Purple
            8: 318.0,   # Magenta
        }
        max_c = np.max(x, axis=1)
        min_c = np.min(x, axis=1)
        chroma = max_c - min_c
        y_hsl_init = 0.2126 * x[:, 0] + 0.7152 * x[:, 1] + 0.0722 * x[:, 2]
        shadow_luma_gate = np.clip((y_hsl_init - 0.10) / 0.16, 0.0, 1.0)
        min_chr_thresh = 0.034 - 0.019 * shadow_luma_gate
        has_color = chroma > min_chr_thresh
        if np.any(has_color):
            r_c, g_c, b_c = x[:, 0], x[:, 1], x[:, 2]
            safe_chr = np.maximum(chroma, 1e-5)
            hue_deg = np.zeros_like(max_c)
            m_r = (max_c == r_c) & has_color
            m_g = (max_c == g_c) & (~m_r) & has_color
            m_b = (~m_r) & (~m_g) & has_color
            hue_deg[m_r] = (60.0 * ((g_c[m_r] - b_c[m_r]) / safe_chr[m_r])) % 360.0
            hue_deg[m_g] = (60.0 * ((b_c[m_g] - r_c[m_g]) / safe_chr[m_g]) + 120.0) % 360.0
            hue_deg[m_b] = (60.0 * ((r_c[m_b] - g_c[m_b]) / safe_chr[m_b]) + 240.0) % 360.0

            chroma_gate = np.clip((chroma - min_chr_thresh) / 0.12, 0.0, 1.0)
            shd_sat_guard = (0.12 + 0.88 * shadow_luma_gate)[:, None]
            for item in hsl_list:
                if not isinstance(item, dict):
                    continue
                raw_ct = item.get("hsl_color_type")
                raw_t = item.get("type")
                if isinstance(raw_ct, (int, float)) and not isinstance(raw_ct, bool):
                    t_id = int(raw_ct)
                elif isinstance(raw_ct, str) and raw_ct.strip().isdigit():
                    t_id = int(raw_ct.strip())
                elif isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool):
                    t_id = int(raw_t)
                elif isinstance(raw_t, str) and raw_t.strip().isdigit():
                    t_id = int(raw_t.strip())
                else:
                    t_id = 0
                if t_id not in hue_centers:
                    continue
                h_shift = float(item.get("h") if "h" in item else (item.get("hue") or 0.0))
                s_shift = float(item.get("s") if "s" in item else (item.get("saturation") or 0.0))
                l_shift = float(item.get("l") if "l" in item else (item.get("lightness") or 0.0))
                if abs(h_shift) < 0.5 and abs(s_shift) < 0.5 and abs(l_shift) < 0.5:
                    continue

                center_deg = hue_centers[t_id]
                half_width = 28.0 if t_id in (1, 2, 3) else 38.0
                ang_diff = np.abs(((hue_deg - center_deg + 180.0) % 360.0) - 180.0)
                w_hue = np.clip(1.0 - ang_diff / half_width, 0.0, 1.0)
                w_hue = (w_hue * w_hue * (3.0 - 2.0 * w_hue)) * chroma_gate
                if not np.any(w_hue > 1e-3):
                    continue

                y_p = 0.2126 * x[:, 0:1] + 0.7152 * x[:, 1:2] + 0.0722 * x[:, 2:3]
                w_col = w_hue[:, None]

                # Hue rotation trong mặt phẳng luma không đổi (giảm chấn ở vùng tối sâu để không xoay nhiễu màu 4:2:0)
                if abs(h_shift) >= 0.5:
                    rad = np.deg2rad(h_shift * 0.28) * w_hue * (0.25 + 0.75 * shadow_luma_gate)
                    cos_a = np.cos(rad)[:, None]
                    sin_a = np.sin(rad)[:, None]
                    diff = x - y_p
                    # Trục trực giao giữ nguyên Luma Rec.709
                    orth = np.stack([
                        0.7874 * diff[:, 1] - 0.7152 * diff[:, 2],
                        -0.2126 * diff[:, 0] + 0.2126 * diff[:, 2],
                        0.7152 * diff[:, 0] - 0.7874 * diff[:, 1],
                    ], axis=-1)
                    x = y_p + diff * cos_a + orth * sin_a

                # Saturation per-hue (chặn khuếch đại đốm nhiễu màu vùng tối khi s_shift > 0)
                if abs(s_shift) >= 0.5:
                    eff_w_col = w_col * shd_sat_guard if s_shift > 0.0 else w_col
                    s_mult = np.clip(1.0 + (s_shift / 100.0) * 0.65 * eff_w_col, 0.0, 1.85)
                    x = y_p + (x - y_p) * s_mult

                # Lightness per-hue
                if abs(l_shift) >= 0.5:
                    l_off = (l_shift / 100.0) * 0.18 * w_col * (0.4 + 0.6 * 4.0 * y_p * (1.0 - y_p))
                    x = x + l_off

            x = np.clip(x, 0.0, 1.0)

    # 7. Saturation v1 tổng thể
    if abs(saturation) > 1e-4:
        sat_gain = max(0.0, min(1.9, 1.0 + saturation * 0.88))
        luma = 0.2126 * x[:, 0:1] + 0.7152 * x[:, 1:2] + 0.0722 * x[:, 2:3]
        x = luma + (x - luma) * sat_gain

    return np.clip(x, 0.0, 1.0).reshape(orig_shape)


def _map_autograde_to_capcut_lumihub(
    pre_rgb: np.ndarray,
    post_rgb: np.ndarray,
    wb: WBResult,
    hilo: HiLoResult,
    lift_offset: float,
    expo: ExposureResult,
    lut_data: Optional[Tuple[int, np.ndarray]],
    floor_norm: float,
    ceil_norm: float,
    intensity: float = 1.0,
    pre_stats: Optional[FrameStats] = None,
) -> Dict[str, Any]:
    """
    AutoGrade v5.4.3 — Resolve v5.4.2-Matched LumiHub + HSL Solver cho CapCut PC 9.x:
      1. Zero-Purple & Sunlight-Safe WB: bảo vệ nắng vàng trên đồi chè/phong cảnh, chặn đẩy
         magenta (`tone <= 0.005`) gây ám tím mây/núi xanh.
      2. Scene-Aware Resolve-Matched Tonality: phân tách chuẩn 5 loại cảnh
         (Low-Key / Hazy Foliage Dehaze `p01 > 0.18` / Bimodal Sky / Backlit / Daylight),
         không ép sáng bầu trời giả lên cảnh chỉ có lá/đồi chè.
      3. Closed-Loop 12-Step LumiHub Solver khớp P01, P50, P95, Saturation theo chuẩn Resolve v5.4.2
         kèm Sky Highlight Ceiling Guard (`Y>0.95 <= 2.0%`, `MaxRGB>0.96 <= 4.5%`) & Shadow Crush Guard (`< 0.8%`).
      4. Fresh Foliage & Sky-Safe HSL (tương đương Node 5 Color Slice Warper v5.4.2).
    """
    alpha = _clamp(intensity, 0.0, 1.0)
    adap_lut = float(getattr(hilo, "adaptive_lut_intensity", 0.85))

    arr = np.asarray(pre_rgb, dtype=np.float32)
    if arr.size < 48 or not np.all(np.isfinite(arr)):
        return {
            "brightness": 0.0, "contrast": 0.0, "saturation": 0.0, "sharpen": 0.0,
            "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0,
            "vignetting": 0.0, "adaptive_lut_intensity": round(_clamp(0.45 + 0.45 * adap_lut, 0.45, 0.90), 4),
            "hsl": [],
        }
    arr = np.clip(arr.reshape(-1, 3), 0.0, 1.0)
    if len(arr) > 36000:
        arr = arr[:: max(1, len(arr) // 36000)]

    r, g, b = arr[:, 0], arr[:, 1], arr[:, 2]
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    if float(np.std(y)) < 0.005:
        return {
            "brightness": 0.0, "contrast": 0.0, "saturation": 0.0, "sharpen": 0.0,
            "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0,
            "vignetting": 0.0, "adaptive_lut_intensity": round(_clamp(0.45 + 0.45 * adap_lut, 0.45, 0.90), 4),
            "hsl": [],
        }
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    sat = np.where(mx > 1e-4, (mx - mn) / np.maximum(mx, 1e-4), 0.0)

    p01, p02, p10, p25, p50, p75, p90, p95, p98 = [
        float(v) for v in np.percentile(y, [1, 2, 10, 25, 50, 75, 90, 95, 98])
    ]
    sat_p50, sat_p90 = [float(v) for v in np.percentile(sat, [50, 90])]

    foliage_frac = float(np.mean((g > b + 0.04) & (g >= r - 0.06) & (sat > 0.14) & (y > 0.08) & (y < 0.88)))
    aqua_frac = float(np.mean((g > r + 0.025) & (b > r + 0.015) & (sat > 0.12)))
    sky_blue_frac = float(np.mean((b > r + 0.07) & (b > g + 0.01) & (y > 0.40)))
    sky_bright_frac = float(np.mean(y > 0.72))
    golden_frac = float(np.mean((r > g + 0.03) & (g > b + 0.05) & (r - b > 0.12) & (sat > 0.20)))
    cb = 128.0 - 37.797 * r - 74.203 * g + 112.0 * b
    cr = 128.0 + 112.0 * r - 93.786 * g - 18.214 * b
    skin_frac = float(np.mean((cb >= 77) & (cb <= 127) & (cr >= 133) & (cr <= 173) & (y > 0.15) & (y < 0.85)))

    # 1. Zero-Purple & Sunlight-Safe WB
    nw_mask = (y >= float(np.percentile(y, 80))) & (mx < 0.985) & (mn > 0.03) & (sat < 0.18)
    has_true_nw = int(np.sum(nw_mask)) >= 60
    valid_mid = (y >= 0.14) & (y <= 0.92) & (mx < 0.985)
    if np.any(valid_mid):
        sat_thresh = min(0.22, float(np.percentile(sat[valid_mid], 15)) + 0.02)
        ach_mask = valid_mid & (sat <= sat_thresh)
    else:
        ach_mask = sat <= float(np.percentile(sat, 15))

    if has_true_nw:
        nw_rgb = np.mean(arr[nw_mask], axis=0)
        nw_conf = _clamp(float(np.mean(nw_mask)) / 0.06, 0.2, 1.0)
    else:
        nw_rgb = np.mean(arr[ach_mask], axis=0) if int(np.sum(ach_mask)) >= 20 else np.mean(arr, axis=0)
        nw_conf = 0.0
    nm_rgb = np.mean(arr[ach_mask], axis=0) if int(np.sum(ach_mask)) >= 20 else np.mean(arr, axis=0)
    ach_mean_sat = float(np.mean(sat[ach_mask])) if int(np.sum(ach_mask)) >= 20 else sat_p50

    nw_y = max(0.08, float(0.2126 * nw_rgb[0] + 0.7152 * nw_rgb[1] + 0.0722 * nw_rgb[2]))
    nm_y = max(0.08, float(0.2126 * nm_rgb[0] + 0.7152 * nm_rgb[1] + 0.0722 * nm_rgb[2]))
    temp_w = float(nw_rgb[0] - nw_rgb[2]) / nw_y
    temp_m = float(nm_rgb[0] - nm_rgb[2]) / nm_y
    tint_w = float(nw_rgb[1] - 0.5 * (nw_rgb[0] + nw_rgb[2])) / nw_y
    tint_m = float(nm_rgb[1] - 0.5 * (nm_rgb[0] + nm_rgb[2])) / nm_y

    if has_true_nw:
        w_nw = _clamp(0.60 + 0.30 * nw_conf, 0.60, 0.90)
        temp_err = w_nw * temp_w + (1.0 - w_nw) * temp_m
        tint_err = w_nw * tint_w + (1.0 - w_nw) * tint_m
        wb_conf = 1.0
    else:
        temp_err = temp_m
        tint_err = tint_m
        wb_conf = _clamp(1.0 - (ach_mean_sat - 0.10) / 0.24, 0.15, 0.75)

    if foliage_frac > 0.35 and not has_true_nw:
        wb_conf *= 0.25

    temp_damp = 0.65 * wb_conf
    if temp_err > 0.0 and (foliage_frac > 0.30 or golden_frac > 0.15):
        temp_damp *= 0.30
    elif temp_err < 0.0 and (aqua_frac + sky_blue_frac) > 0.55 and not has_true_nw:
        temp_damp *= 0.50
    temperature = _clamp(-temp_damp * _shrink(temp_err - 0.012, 0.015) * 0.50, -0.10, 0.10) * alpha

    tint_damp = (0.55 if skin_frac < 0.08 else 0.40) * wb_conf
    if aqua_frac > 0.45 and tint_err > 0.0 and not has_true_nw:
        tint_damp *= 0.50
    tone = _clamp(tint_damp * _shrink(tint_err, 0.010) * 0.45, -0.06, 0.06) * alpha
    if foliage_frac > 0.30 and tone > 0.005 * alpha:
        tone = 0.005 * alpha

    # 2. Resolve v5.4.2-Matched Scene Classification & Target Tonality
    is_low_key = (p50 < 0.24) and (p90 < 0.58)
    is_hazy_foliage = (foliage_frac > 0.45) and (sky_bright_frac < 0.05) and (p01 > 0.18)
    is_bimodal_sky = (sky_bright_frac > 0.22) and (p10 < 0.28)
    is_backlit = (p50 < 0.32) and (p95 > 0.76)

    if is_low_key:
        des_p01 = min(p01, 0.045)
        des_p50 = _clamp(max(p50, 0.26), 0.26, 0.34)
        des_p95 = min(0.86, max(p95, 0.74))
        des_sat = max(sat_p50, 0.44)
    elif is_hazy_foliage:
        des_p01 = min(max(0.115, p01 * 0.56), 0.132)
        des_p50 = _clamp(p50 * 0.89, 0.335, 0.375)
        des_p95 = _clamp(p95 * 1.02, 0.54, 0.64)
        des_sat = min(0.90, max(sat_p50 * 1.50, 0.82))
    elif is_bimodal_sky:
        des_p01 = min(max(0.105, p01 * 0.78), 0.142)
        des_p50 = _clamp(p50 + 0.22 * (0.44 - p50), 0.37, 0.495)
        des_p95 = min(0.938, max(p95, 0.89))
        des_sat = min(0.60, max(sat_p50 * 1.28, 0.36))
    elif is_backlit:
        des_p01 = max(0.040, min(p01 + 0.015, 0.075))
        des_p50 = _clamp(p50 + 0.58 * (0.38 - p50), 0.32, 0.42)
        des_p95 = min(0.88, max(p95, 0.80))
        des_sat = _clamp(sat_p50 * 0.96, 0.42, 0.52)
    else:
        des_p01 = min(max(0.070, p01 * 0.85), 0.122)
        des_p50 = _clamp(p50 + 0.68 * (0.515 - p50), 0.44, 0.515)
        des_p95 = min(0.90, max(p95 + 0.14, 0.78))
        des_sat = min(0.72, max(sat_p50 * 1.12, 0.41))

    # 3. Fresh Foliage & Sky-Safe HSL (tương đương Node 5 Color Slice Warper v5.4.2)
    hsl_list: List[Dict[str, Any]] = []
    if foliage_frac > 0.28 and alpha >= 0.3:
        y_s = int(round((14 if is_hazy_foliage else 9) * alpha))
        g_s = int(round((16 if is_hazy_foliage else 10) * alpha))
        g_l = -int(round((6 if is_hazy_foliage else 2) * alpha))
        hsl_list.append({"type": 3, "color": "#FFF2F224", "h": 0, "s": y_s, "l": 0})
        hsl_list.append({"type": 4, "color": "#FF5AE645", "h": -int(round(2 * alpha)), "s": g_s, "l": g_l})
    if (sky_blue_frac + aqua_frac) > 0.12 and alpha >= 0.3:
        hsl_list.append({"type": 6, "color": "#FF2E8BFF", "h": 0, "s": int(round(6 * alpha)), "l": -int(round(2 * alpha))})

    # 4. Closed-Loop 12-Step LumiHub Solver Matching Resolve v5.4.2
    brightness_val = 0.0
    contrast_val = 0.0
    white_val = 0.0
    black_val = 0.0
    shadow_val = 0.0
    saturation_val = _clamp((des_sat - sat_p50) * 0.95, 0.02, 0.34 if is_hazy_foliage else 0.26)
    if skin_frac > 0.12:
        saturation_val = min(saturation_val, 0.12)
    if sat_p90 > 0.88 and not is_hazy_foliage:
        saturation_val = min(saturation_val, 0.12)

    for _ in range(12):
        cand_lh = {
            "brightness": brightness_val,
            "contrast": contrast_val,
            "saturation": saturation_val,
            "shadow": shadow_val,
            "white": white_val,
            "black": black_val,
            "temperature": temperature,
            "tone": tone,
            "hsl": hsl_list,
        }
        sim_px = apply_capcut_lumihub_to_rgb(arr, cand_lh)
        sim_y = 0.2126 * sim_px[:, 0] + 0.7152 * sim_px[:, 1] + 0.0722 * sim_px[:, 2]
        sp01, sp50, sp95 = [float(v) for v in np.percentile(sim_y, [1, 50, 95])]
        smx = np.max(sim_px, axis=1)
        smn = np.min(sim_px, axis=1)
        ssat_med = float(np.median(np.where(smx > 1e-4, (smx - smn) / np.maximum(smx, 1e-4), 0.0)))

        e50 = des_p50 - sp50
        e95 = des_p95 - sp95
        e01 = des_p01 - sp01
        esat = des_sat - ssat_med

        brightness_val = _clamp(brightness_val + e50 * 0.60, -0.14, 0.14)
        white_val = _clamp(white_val + (e95 - e50 * 0.45) * 0.75, -0.24, 0.18)
        black_val = _clamp(black_val + (e01 - e50 * 0.35) * 0.95, -0.26, 0.08)
        span_err = (des_p95 - des_p01) - (sp95 - sp01)
        contrast_val = _clamp(contrast_val + span_err * 0.22, -0.06, 0.18)
        sat_cap = 0.14 if skin_frac > 0.12 else (0.38 if is_hazy_foliage else 0.28)
        saturation_val = _clamp(saturation_val + esat * 0.45, 0.0, sat_cap)

        # Sky Highlight Ceiling Guard (khớp Resolve v5.4.2)
        y_clip = float(np.mean(sim_y > 0.95))
        m_clip = float(np.mean(smx > 0.96))
        if y_clip > 0.020 or m_clip > 0.045:
            white_val = _clamp(white_val - 0.035, -0.26, 0.12)
            brightness_val = _clamp(brightness_val - 0.015, -0.14, 0.12)

        # Shadow Crush Guard
        crush = float(np.mean(sim_y < 0.03))
        if crush > 0.008:
            black_val = _clamp(black_val + 0.030, -0.24, 0.10)
            shadow_val = _clamp(shadow_val + 0.020, 0.0, 0.08)

    brightness_val *= alpha
    contrast_val *= alpha
    white_val *= alpha
    black_val *= alpha
    shadow_val *= alpha
    saturation_val *= alpha
    sharpen_out = 0.0 if (is_low_key or p50 < 0.34 or p02 <= 0.10) else round(0.02 * alpha, 4)

    return {
        "brightness": round(brightness_val, 4),
        "contrast": round(contrast_val, 4),
        "saturation": round(saturation_val, 4),
        "sharpen": sharpen_out,
        "shadow": round(shadow_val, 4),
        "white": round(white_val, 4),
        "black": round(black_val, 4),
        "temperature": round(temperature, 4),
        "tone": round(tone, 4),
        "vignetting": 0.0,
        "adaptive_lut_intensity": round(_clamp(0.45 + 0.45 * adap_lut, 0.45, 0.90), 4),
        "hsl": hsl_list,
    }


_AUTOGRADE_CACHE_VERSION = "v5_4_3_resolve_matched"
_AUTOGRADE_REPORT_CACHE: Dict[Tuple[str, str, float, int, int, int], ClipAutoGradeReport] = {}
_AUTOGRADE_DISK_CACHE_LOCK = threading.Lock()
_AUTOGRADE_DISK_CACHE_LOADED = False
_AUTOGRADE_DISK_CACHE_PATH = Path(tempfile.gettempdir()) / "thodung_cloud_cache" / "autograde_cache.json"


def _load_autograde_disk_cache() -> None:
    global _AUTOGRADE_DISK_CACHE_LOADED
    if _AUTOGRADE_DISK_CACHE_LOADED:
        return
    with _AUTOGRADE_DISK_CACHE_LOCK:
        if _AUTOGRADE_DISK_CACHE_LOADED:
            return
        _AUTOGRADE_DISK_CACHE_LOADED = True
        if not _AUTOGRADE_DISK_CACHE_PATH.is_file():
            return
        try:
            raw = json.loads(_AUTOGRADE_DISK_CACHE_PATH.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(raw, dict) or raw.get("__version__") != _AUTOGRADE_CACHE_VERSION:
                return
            for k_str, val in raw.items():
                if k_str == "__version__" or not isinstance(val, dict):
                    continue
                parts = k_str.split("|")
                if len(parts) != 6:
                    continue
                ck = (parts[0], parts[1], float(parts[2]), int(parts[3]), int(parts[4]), int(parts[5]))
                rep = ClipAutoGradeReport(
                    video_path=val["video_path"],
                    scene_mode=val["scene_mode"],
                    shadow_floor_10bit=int(val["shadow_floor_10bit"]),
                    highlight_ceil_10bit=int(val["highlight_ceil_10bit"]),
                    pre_stats=FrameStats(**val["pre_stats"]),
                    wb=WBResult(**val["wb"]),
                    hilo=HiLoResult(**val["hilo"]),
                    lift_scenario=val["lift_scenario"],
                    lift_offset=float(val["lift_offset"]),
                    expo=ExposureResult(**val["expo"]),
                    post_mean_luma=float(val["post_mean_luma"]),
                    post_p02_luma=float(val["post_p02_luma"]),
                    post_p99_luma=float(val["post_p99_luma"]),
                    post_abs_max=float(val["post_abs_max"]),
                    capcut_lumihub=val["capcut_lumihub"],
                    generated_cube_path=val.get("generated_cube_path", ""),
                )
                _AUTOGRADE_REPORT_CACHE[ck] = rep
        except Exception:
            pass


def _save_autograde_disk_cache() -> None:
    with _AUTOGRADE_DISK_CACHE_LOCK:
        try:
            _AUTOGRADE_DISK_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            serializable: Dict[str, Any] = {"__version__": _AUTOGRADE_CACHE_VERSION}
            for ck, rep in list(_AUTOGRADE_REPORT_CACHE.items()):
                k_str = f"{ck[0]}|{ck[1]}|{ck[2]}|{ck[3]}|{ck[4]}|{ck[5]}"
                serializable[k_str] = asdict(rep)
            _AUTOGRADE_DISK_CACHE_PATH.write_text(json.dumps(serializable, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def _synthesize_rgb_from_fallback_stats(stats_dict: Dict[str, float], n_samples: int = 9000) -> np.ndarray:
    """
    Tổng hợp phân bố pixel mẫu từ `luma_mean`, `luma_contrast`, `warmth` (trong `motion_cache.json` / `catalog`)
    khi file video nằm trên ổ mạng ngoại tuyến hoặc chưa đọc trực tiếp được, đảm bảo mọi clip trên Timeline
    vẫn được cân bằng mật độ sáng (Brightness Density) chính xác theo đúng thông số thực của clip.
    Lưu ý: `luma_contrast` trong `motion_cache.json` là biên độ P95 - P05 (~0.40..0.75), tương đương ~3.3 * std_y.
    """
    mean_y = _clamp(float(stats_dict.get("luma_mean", 0.445)), 0.12, 0.85)
    raw_c = float(stats_dict.get("luma_contrast", 0.52))
    # Chuyển đổi biên độ P95-P05 sang độ lệch chuẩn thực tế (~0.11..0.20)
    std_y = _clamp(raw_c * 0.28 if raw_c > 0.26 else raw_c, 0.07, 0.19)
    warmth = _clamp(float(stats_dict.get("warmth", 0.0)), -0.35, 0.35)

    u = np.linspace(0.002, 0.998, n_samples, dtype=np.float32)
    z = np.clip(0.58 * np.log(u / (1.0 - u)), -2.15, 2.25)
    lo_bound = max(0.115, mean_y - 2.05 * std_y)
    hi_bound = min(0.945, mean_y + 2.25 * std_y)
    y_arr = np.clip(mean_y + z * std_y, lo_bound, hi_bound)
    r_arr = np.clip(y_arr + warmth * 0.08, 0.02, 0.96)
    b_arr = np.clip(y_arr - warmth * 0.08, 0.02, 0.96)
    g_arr = np.clip((y_arr - 0.2126 * r_arr - 0.0722 * b_arr) / 0.7152, 0.02, 0.96)
    return np.stack([r_arr, g_arr, b_arr], axis=-1).astype(np.float32)


def analyze_and_grade_video_clip(
    video_path: str,
    lut_path: Optional[str] = None,
    lut_intensity: float = 1.0,
    day_shadow_floor: int = DAY_SHADOW_FLOOR_10BIT,
    night_shadow_floor: int = NIGHT_SHADOW_FLOOR_10BIT,
    highlight_ceil: int = HIGHLIGHT_CEIL_10BIT,
    cube_output_dir: Optional[Path] = None,
    clip_index: int = 1,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    fallback_stats: Optional[Dict[str, float]] = None,
) -> Optional[ClipAutoGradeReport]:
    """
    Thực thi trọn vẹn quy trình 6 bước AutoGrade v2 trên 1 file video:
      #0. Lấy mẫu 5 khung rải đều clip (nhảy trực tiếp tới keyframe qua stss index), đo P0.5 / P99.5 xấu nhất.
      #1. Vùng Near-White W (85–97%) & Midtone M (25–75%), lọc pixel có kênh >= 250 hoặc <= 5.
      #2 & #3. Lỗi màu chuẩn hoá theo độ sáng Yw, Ym + Soft-threshold shrink(e, T) với g = 0.5 (ấm) / 0.9 (lạnh).
      #4. Vòng kín WB (tối đa 2 vòng): áp -> đo phần dư -> cộng thêm Δ = -shrink(dư, T) / K.
      #5. Cân bằng Mật Độ Sáng (Brightness Density Equalization) SAU khi Temp/Tint xong kèm khóa trần 960/1023.
      #6. LUT thích ứng Intensity = max(i_hi, i_lo) + Bù mở dải sáng trên (white/contrast) cho cảnh thiếu sáng.
    """
    if not video_path:
        return None
    _load_autograde_disk_cache()
    eff_lut_path = str(lut_path or "").strip() or DEFAULT_REDONE_LUT_PATH
    cache_key = (
        str(video_path).replace("\\", "/").strip().lower(),
        eff_lut_path.replace("\\", "/").strip().lower(),
        round(float(lut_intensity), 3),
        int(day_shadow_floor),
        int(night_shadow_floor),
        int(highlight_ceil),
    )
    if cube_output_dir is None and cache_key in _AUTOGRADE_REPORT_CACHE:
        return _AUTOGRADE_REPORT_CACHE[cache_key]

    rgb_01 = extract_video_frame_rgb(video_path, num_frames=5, start_sec=start_sec, end_sec=end_sec)
    used_fallback = False
    if (rgb_01 is None or len(rgb_01) == 0) and fallback_stats:
        rgb_01 = _synthesize_rgb_from_fallback_stats(fallback_stats)
        used_fallback = True
    if rgb_01 is None or len(rgb_01) == 0:
        return None

    # Phân loại sơ bộ ngày / cảnh có vùng tối sâu (low_key) / đêm để giới hạn độ nâng chân đen tối đa (+43/1023), chống nổ hạt noise:
    luma_init = 0.2126 * rgb_01[:, 0] + 0.7152 * rgb_01[:, 1] + 0.0722 * rgb_01[:, 2]
    mean_init = float(np.mean(luma_init))
    p005_init, p25_init, p98_init = [float(v) for v in np.percentile(luma_init, [0.5, 25.0, 98.0])]
    is_night = (mean_init < 0.12) and (p98_init < 0.38)
    max_safe_floor_10bit = int(round((p005_init + 0.042) * 1023.0))
    if is_night:
        scene_mode = "night"
        shadow_floor_10bit = int(night_shadow_floor)
    elif max_safe_floor_10bit < int(day_shadow_floor):
        scene_mode = "low_key"
        shadow_floor_10bit = int(max(int(night_shadow_floor), min(int(day_shadow_floor), max_safe_floor_10bit)))
    else:
        scene_mode = "day"
        shadow_floor_10bit = int(day_shadow_floor)
    highlight_ceil_10bit = int(highlight_ceil)

    floor_norm = float(shadow_floor_10bit) / 1023.0
    ceil_norm = float(highlight_ceil_10bit) / 1023.0

    # Bước #0 & #1: Tính FrameStats với P0.5 / P99.5 worst-case và vùng Near-White W (85–97%)
    pre_stats = compute_frame_stats(
        rgb_01,
        num_frames_hint=5,
        floor_norm=floor_norm,
        ceil_norm=ceil_norm,
    )

    lut_data = load_cube_lut(eff_lut_path)

    # Bước #2, #3, #4: White Balance vòng kín (Closed-Loop 2 vòng, chuẩn hoá theo Yw & Ym, Soft-threshold shrink)
    wb = compute_wb(pre_stats, rgb_samples=rgb_01, max_iterations=2)

    # Áp WB lên mảng mẫu để đo luma thực tế SAU khi Temp/Tint xong
    wb_off = np.array([wb.cdl_offset_r, wb.cdl_offset_g, wb.cdl_offset_b], dtype=np.float32)
    wb_px = np.clip(rgb_01 + wb_off, 0.0, 1.0)
    wb_stats = compute_frame_stats(
        wb_px,
        num_frames_hint=pre_stats.frames_sampled,
        floor_norm=floor_norm,
        ceil_norm=ceil_norm,
    )

    # Bước #5: Tính Exposure SAU khi Temp/Tint xong (đưa Ym về 0.391, bảo vệ trần 960/1023)
    expo, exp_px = compute_post_wb_exposure(
        wb_px,
        wb_stats,
        highlight_ceil_10bit=highlight_ceil_10bit,
    )

    # Bước #6: LUT thích ứng & HiLo không chồng chéo
    hilo, _ = analyze_hilo(
        rgb_01,
        pre_stats,
        wb,
        shadow_floor_10bit=shadow_floor_10bit,
        highlight_ceil_10bit=highlight_ceil_10bit,
        exp_px=exp_px,
    )

    lift_offset, lift_scenario = determine_lift_offset(wb, hilo, expo.gain)

    # Tính mảng pixel POST hoàn chỉnh sau cả 6 bước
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
    # Ánh xạ sang LumiHub + HSL của CapCut PC 9.x (vignetting = 0.0, không chồng White/Contrast lên LUT)
    capcut_lumihub = _map_autograde_to_capcut_lumihub(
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

    lh_px = apply_capcut_lumihub_to_rgb(rgb_01, capcut_lumihub)
    lh_luma = 0.2126 * lh_px[:, 0] + 0.7152 * lh_px[:, 1] + 0.0722 * lh_px[:, 2]
    post_mean_luma = round(float(np.mean(lh_luma)), 4)
    post_p02_luma = round(max(floor_norm, float(np.percentile(lh_luma, 0.5))), 4)
    post_p99_luma = round(min(ceil_norm, float(np.percentile(lh_luma, 99.5))), 4)
    post_abs_max = round(min(ceil_norm, float(np.max(lh_px))), 4)

    generated_cube_path = ""
    if cube_output_dir is not None:
        safe_stem = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in Path(video_path).stem)[:32]
        out_cube = Path(cube_output_dir) / f"autograde_{clip_index:02d}_{safe_stem}.cube"
        generated_cube_path = write_combined_cube_file(
            out_cube,
            wb,
            hilo,
            lift_offset,
            expo.gain,
            lut_data,
            floor_norm,
            ceil_norm,
            exposure_offset=expo.exposure_offset,
        )

    report_obj = ClipAutoGradeReport(
        video_path=video_path,
        scene_mode=scene_mode,
        shadow_floor_10bit=shadow_floor_10bit,
        highlight_ceil_10bit=highlight_ceil_10bit,
        pre_stats=pre_stats,
        wb=wb,
        hilo=hilo,
        lift_scenario=lift_scenario,
        lift_offset=lift_offset,
        expo=expo,
        post_mean_luma=post_mean_luma,
        post_p02_luma=post_p02_luma,
        post_p99_luma=post_p99_luma,
        post_abs_max=post_abs_max,
        capcut_lumihub=capcut_lumihub,
        generated_cube_path=generated_cube_path,
    )
    if cube_output_dir is None and not used_fallback:
        _AUTOGRADE_REPORT_CACHE[cache_key] = report_obj
        _save_autograde_disk_cache()
    return report_obj
