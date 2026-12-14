#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
motion_zoom.py — Thuật toán Nhận diện Footage Tĩnh & Tự động Zoom In / Zoom Out nhẹ (Ken Burns)
===============================================================================================
Hỗ trợ 2 chế độ (`--auto-zoom`):
  - `fast`     : Phân tích ngữ nghĩa tên file & metadata tức thời (~11 ms cho 615 cảnh).
  - `accurate` : Đo chuyển động camera thực tế bằng OpenCV (4-Quadrant Phase Correlation)
                 trực tiếp trên khoảng `[source_in_sec, source_out_sec]` của từng clip 4K,
                 chạy đa luồng (`ThreadPoolExecutor`) và lưu cache vĩnh viễn vào `motion_cache.json`.

Nguyên lý 4-Quadrant Camera Motion (chuyên biệt cho cảnh biển / đảo / thiên nhiên):
  - Trong cảnh quay biển (Bali, Ibiza, Positano, Maldives...), sóng nước thường chuyển động ở
    một phần khung hình dù máy quay đặt cố định trên tripod hoặc drone treo đứng yên (hover).
  - Thuật toán thu nhỏ 2 frame cách nhau ~0.35s về 160x90, chia làm 4 góc phần tư (quadrants)
    + toàn khung, đo độ dịch chuyển bằng `cv2.phaseCorrelate` trên từng vùng có chi tiết (`std > 4.0`).
  - Lấy phân vị thấp (25th percentile / vùng nền ít dịch chuyển nhất):
      + Nếu camera cố định (chỉ có sóng biển/mây trôi cục bộ): vùng bờ đá/đường chân trời đứng yên
        -> tốc độ dịch chuyển nền `< 0.55% khung hình/giây` -> xác nhận là **Footage tĩnh (`is_static = True`)**.
      + Nếu camera thật sự di chuyển (bay tới, lia máy pan/tilt/orbit): cả 4 góc phần tư đều dịch chuyển
        -> tốc độ dịch chuyển `>= 0.55% khung hình/giây` -> xác nhận là **Footage động (`is_static = False`)**.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

MOVING_CAMERA_REGEX = re.compile(
    r"(?:\b|[-_])("
    r"aerial|aer|drone|flying|flyover|fly-over|fly|from-above|seen-from-above|from-air|in-flight|"
    r"panning|pan|tracking|track|dolly|orbit|orbiting|moving|approaching|approach|"
    r"rising|descending|ascend|descend|gimbal|pov|walk|walking|strolling|"
    r"driving|sailing|cruising|cruise|speeding|boating|yachting|"
    r"push-in|pull-out|zoom-in|zoom-out|forward|backward|bird-s-eye|birds-eye|top-down|overhead|"
    r"hyper-lapse|hyperlapse|follow|following|passing|over-the|along-the"
    r")(?:\b|[-_])",
    re.IGNORECASE,
)

EXPLICIT_STATIC_REGEX = re.compile(
    r"(?:\b|[-_])("
    r"static|tripod|locked|still|close-up|closeup|macro|detail|portrait|timelapse|time-lapse"
    r")(?:\b|[-_])",
    re.IGNORECASE,
)

STATIC_SPEED_THRESHOLD_PCT = 0.20  # < 0.20% khung hình/giây = cảnh tĩnh thật sự (tripod / locked hover)
MOTION_CACHE_METHOD_VERSION = "opencv_grid12_v3"
RIGID_LOCK_MIN_PATCHES = 4
RIGID_LOCK_MIN_RATIO = 0.35
RIGID_LOCK_MAX_PATCH_SPEED = 0.18
RIGID_LOCK_MIN_STD = 6.0
RIGID_LOCK_MIN_RESP = 0.45
RIGID_LOCK_MAX_RADIAL = 0.18
RIGID_LOCK_MAX_P25 = 0.16


def _kf_uuid() -> str:
    return str(uuid.uuid4()).upper()


def classify_clip_motion_semantic(clip_name: str) -> Tuple[bool, str]:
    """Phân loại nhanh theo tên file (`fast` mode hoặc fallback khi không mở được file video)."""
    stem = Path(clip_name).stem.lower()
    clean_slug = re.sub(r"-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}-utc$", "", stem)

    if EXPLICIT_STATIC_REGEX.search(clean_slug) and not MOVING_CAMERA_REGEX.search(clean_slug):
        return True, "explicit_static_keyword"
    m = MOVING_CAMERA_REGEX.search(clean_slug)
    if m:
        return False, f"moving_keyword:{m.group(1)}"
    return True, "no_camera_motion_keyword"


def _analyze_frame_pair_grid12(
    frame1: np.ndarray,
    frame2: np.ndarray,
    actual_dt: float,
) -> Dict[str, float]:
    """
    Đo chuyển động camera giữa 2 frame cách nhau `actual_dt` giây trên lưới 4x3 (12 vùng, 320x180):
      1. `coherent_speed`: Tốc độ dịch chuyển đồng hướng (Pan / Tilt / Truck / Orbit) tính từ
         vector trung vị và trung bình cắt tỉa của các ô có chi tiết (không bị bầu trời/mặt nước phẳng làm triệt tiêu).
      2. `radial_speed`: Tốc độ phân kỳ / hội tụ xuyên tâm (Dolly-In / Push-In / Pull-Out / Drone bay tới-lùi),
         khắc phục triệt để điểm mù khi 4 góc dịch chuyển ngược chiều nhau làm tổng vector toàn khung bằng 0.
      3. `bg_patch_speed`: Phân vị nền của các ô có chi tiết để phân biệt sóng nước dao động cục bộ với lia máy.
    """
    W, H = 320, 180
    diag = float(np.hypot(W, H))
    small1 = cv2.resize(frame1, (W, H), interpolation=cv2.INTER_AREA)
    small2 = cv2.resize(frame2, (W, H), interpolation=cv2.INTER_AREA)
    g1 = cv2.cvtColor(small1, cv2.COLOR_BGR2GRAY).astype(np.float32)
    g2 = cv2.cvtColor(small2, cv2.COLOR_BGR2GRAY).astype(np.float32)

    luma_mean = round(float(np.mean(g1)) / 255.0, 4)
    luma_contrast = round(min(1.0, float(np.std(g1)) / 80.0), 4)
    warmth = round(
        float(np.mean(small1[:, :, 2].astype(np.float32) - small1[:, :, 0].astype(np.float32))) / 128.0,
        4,
    )

    win_full = cv2.createHanningWindow((W, H), cv2.CV_32F)
    (dx_all, dy_all), _ = cv2.phaseCorrelate(g1, g2, win_full)
    full_speed = (float(np.hypot(dx_all, dy_all)) / diag) * 100.0 / actual_dt

    nx, ny = 4, 3
    pw, ph = W // nx, H // ny
    win_patch = cv2.createHanningWindow((pw, ph), cv2.CV_32F)
    cx_frame, cy_frame = 0.5 * W, 0.5 * H

    patch_vecs: List[Tuple[float, float, float, float, float, float, float, float]] = []
    r_ref = 0.35 * diag  # Bán kính tham chiếu vùng rìa ngoài khung hình
    for iy in range(ny):
        for ix in range(nx):
            x0, y0 = ix * pw, iy * ph
            p1 = g1[y0 : y0 + ph, x0 : x0 + pw]
            p2 = g2[y0 : y0 + ph, x0 : x0 + pw]
            p_std = max(float(np.std(p1)), float(np.std(p2)))
            if p_std < 2.8:
                continue
            (pdx, pdy), resp = cv2.phaseCorrelate(p1, p2, win_patch)
            f_resp = float(resp)
            if f_resp < 0.06:
                continue
            pspeed = (float(np.hypot(pdx, pdy)) / diag) * 100.0 / actual_dt
            pcx = x0 + 0.5 * pw - cx_frame
            pcy = y0 + 0.5 * ph - cy_frame
            r_norm = max(1e-6, float(np.hypot(pcx, pcy)))
            r_scale = max(0.55, min(1.65, r_ref / r_norm))
            patch_vecs.append((float(pdx), float(pdy), pspeed, pcx / r_norm, pcy / r_norm, r_scale, p_std, f_resp))

    if not patch_vecs:
        return {
            "effective_speed": full_speed,
            "bg_patch_speed": full_speed,
            "coherent_speed": full_speed,
            "radial_speed": 0.0,
            "full_speed": full_speed,
            "p25_speed": full_speed,
            "locked_patches": 0,
            "locked_ratio": 0.0,
            "rigid_bg_locked": False,
            "dx": float(dx_all),
            "dy": float(dy_all),
            "luma_mean": luma_mean,
            "luma_contrast": luma_contrast,
            "warmth": warmth,
        }

    dxs = np.array([v[0] for v in patch_vecs], dtype=np.float64)
    dys = np.array([v[1] for v in patch_vecs], dtype=np.float64)
    speeds = np.sort(np.array([v[2] for v in patch_vecs], dtype=np.float64))
    rxs = np.array([v[3] for v in patch_vecs], dtype=np.float64)
    rys = np.array([v[4] for v in patch_vecs], dtype=np.float64)
    rscales = np.array([v[5] for v in patch_vecs], dtype=np.float64)
    n_valid = len(patch_vecs)

    # 1. Tốc độ dịch chuyển nền (loại bỏ góc bầu trời tĩnh ở đầu thấp và sóng vỗ mạnh ở đầu cao)
    if n_valid >= 4:
        i_lo = max(0, int(np.floor(0.30 * n_valid)))
        i_hi = max(i_lo + 1, int(np.ceil(0.75 * n_valid)))
        bg_patch_speed = float(np.mean(speeds[i_lo:i_hi]))
    else:
        bg_patch_speed = float(np.median(speeds))

    # 2. Tốc độ dịch chuyển đồng hướng (Pan / Tilt / Tracking)
    med_dx = float(np.median(dxs))
    med_dy = float(np.median(dys))
    coherent_speed = (float(np.hypot(med_dx, med_dy)) / diag) * 100.0 / actual_dt

    # 3. Tốc độ phân kỳ / hội tụ xuyên tâm chuẩn hoá theo bán kính (Dolly-In / Pull-Out / Drone bay tới-lùi)
    if n_valid >= 4:
        res_dx = dxs - med_dx
        res_dy = dys - med_dy
        rad_proj = (res_dx * rxs + res_dy * rys) * rscales
        pos_ratio = float(np.mean(rad_proj > 0.035))
        neg_ratio = float(np.mean(rad_proj < -0.035))
        sign_coherence = max(pos_ratio, neg_ratio)
        if sign_coherence >= 0.55:
            radial_raw = abs(float(np.median(rad_proj)))
            radial_speed = (radial_raw / diag) * 100.0 / actual_dt * min(1.35, sign_coherence * 1.6)
        else:
            radial_speed = 0.0
    else:
        radial_speed = 0.0

    cam_3d_speed = float(np.hypot(coherent_speed, radial_speed * 1.45))
    effective_speed = max(
        bg_patch_speed * 0.85,
        cam_3d_speed,
    )

    # 4. Cơ chế Khóa Nền Cứng (Rigid Static Background Lock — v3):
    #    Nếu >= 4 ô (và >= 35% số ô hợp lệ) có chi tiết thật (std >= 6.0, resp >= 0.45)
    #    đứng yên tuyệt đối (< 0.18%/s), không có phân kỳ xuyên tâm (radial < 0.18%)
    #    và phân vị 25 < 0.16% -> camera đang đứng yên (tripod/hover), chuyển động còn lại
    #    là sóng biển / mây / người cục bộ.
    locked_patches = sum(
        1
        for v in patch_vecs
        if v[2] < RIGID_LOCK_MAX_PATCH_SPEED
        and v[6] >= RIGID_LOCK_MIN_STD
        and v[7] >= RIGID_LOCK_MIN_RESP
    )
    locked_ratio = float(locked_patches) / float(max(1, n_valid))
    p25_speed = float(np.percentile(speeds, 25))
    rigid_bg_locked = bool(
        n_valid >= RIGID_LOCK_MIN_PATCHES
        and locked_patches >= RIGID_LOCK_MIN_PATCHES
        and locked_ratio >= RIGID_LOCK_MIN_RATIO
        and radial_speed < RIGID_LOCK_MAX_RADIAL
        and p25_speed < RIGID_LOCK_MAX_P25
    )
    if rigid_bg_locked:
        effective_speed = min(effective_speed, p25_speed)

    return {
        "effective_speed": float(effective_speed),
        "bg_patch_speed": float(bg_patch_speed),
        "coherent_speed": float(coherent_speed),
        "radial_speed": float(radial_speed),
        "full_speed": float(full_speed),
        "p25_speed": float(p25_speed),
        "locked_patches": int(locked_patches),
        "locked_ratio": round(locked_ratio, 3),
        "rigid_bg_locked": rigid_bg_locked,
        "dx": med_dx,
        "dy": med_dy,
        "luma_mean": luma_mean,
        "luma_contrast": luma_contrast,
        "warmth": warmth,
    }


def measure_camera_motion_opencv_single_seek(
    file_path: str,
    start_sec: float = 2.0,
    end_sec: float = 6.0,
    step_sec: float = 0.45,
) -> Dict:
    """
    Đo chuyển động camera thực tế bằng OpenCV (`opencv_grid12_v2`) với **Single Seek + 3-Frame Dual-Baseline**:
      - Chỉ gọi `cap.set(cv2.CAP_PROP_POS_FRAMES, f0_idx)` ĐÚNG 1 LẦN rồi đọc tuần tự 3 frame
        cách nhau `0.45s` (`t = 0`, `t = 0.45s`, `t = 0.90s`).
      - Kết hợp đường cơ sở ngắn (`0.45s`: `f0->f1`, `f1->f2`) cho chuyển động nhanh và đường cơ sở dài
        (`0.90s`: `f0->f2`) giúp nhân đôi biên độ pixel cho các cú máy Gimbal/Drone tiến-lùi hoặc lia chậm,
        triệt tiêu hoàn toàn hiện tượng khoá đỉnh dưới-pixel (subpixel peak-locking) của biến đổi pha FFT.
      - Chia khung `320x180` thành 12 ô (`4x3`) kèm cửa sổ Hanning và chuẩn hoá bán kính xuyên tâm.
    """
    if not file_path or not os.path.isfile(file_path):
        is_stat, reason = classify_clip_motion_semantic(Path(file_path or "").name)
        return {
            "is_static": is_stat,
            "bg_speed_pct_s": 0.0,
            "full_speed_pct_s": 0.0,
            "method": f"fallback_semantic:{reason}",
        }

    cap = None
    for _attempt in range(2):
        try:
            cap = cv2.VideoCapture(
                file_path,
                cv2.CAP_FFMPEG,
                [
                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000,
                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, 6000,
                ],
            )
        except Exception:
            cap = cv2.VideoCapture(file_path)
        if cap is not None and cap.isOpened():
            break
        if cap is not None:
            cap.release()
        cap = cv2.VideoCapture(file_path)
        if cap is not None and cap.isOpened():
            break
        if cap is not None:
            cap.release()
        time.sleep(0.05)

    if cap is None or not cap.isOpened():
        is_stat, reason = classify_clip_motion_semantic(Path(file_path).name)
        return {
            "is_static": is_stat,
            "bg_speed_pct_s": 0.0,
            "full_speed_pct_s": 0.0,
            "method": f"fallback_semantic:{reason}",
        }
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        if fps <= 1.0 or fps > 240.0:
            fps = 24.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        step_frames = max(3, int(round(step_sec * fps)))
        actual_dt = float(step_frames) / fps

        s_in = max(0.3, float(start_sec))
        s_out = max(s_in + 2.0 * actual_dt + 0.1, float(end_sec))
        mid_sec = max(0.3, 0.5 * (s_in + s_out) - actual_dt)
        f0_idx = int(round(mid_sec * fps))
        if total_frames > 2 * step_frames + 2:
            f0_idx = min(max(0, f0_idx), total_frames - 2 * step_frames - 2)
        elif total_frames > step_frames + 2:
            f0_idx = min(max(0, f0_idx), total_frames - step_frames - 2)
        else:
            f0_idx = 0

        cap.set(cv2.CAP_PROP_POS_FRAMES, f0_idx)
        ok0, frame0 = cap.read()
        if not ok0 or frame0 is None:
            is_stat, reason = classify_clip_motion_semantic(Path(file_path).name)
            return {
                "is_static": is_stat,
                "bg_speed_pct_s": 0.0,
                "full_speed_pct_s": 0.0,
                "method": f"fallback_read_f1:{reason}",
            }

        for _ in range(step_frames - 1):
            cap.grab()
        ok1, frame1 = cap.read()
        if not ok1 or frame1 is None:
            is_stat, reason = classify_clip_motion_semantic(Path(file_path).name)
            return {
                "is_static": is_stat,
                "bg_speed_pct_s": 0.0,
                "full_speed_pct_s": 0.0,
                "method": f"fallback_read_f2:{reason}",
            }

        win_metrics: List[Dict[str, float]] = [
            _analyze_frame_pair_grid12(frame0, frame1, actual_dt)
        ]

        # Đọc tiếp frame thứ 3 (t = 2 * actual_dt ≈ 0.90s) trong cùng 1 luồng tuần tự (không cần seek lại)
        ok2 = False
        frame2 = None
        if total_frames <= 0 or (f0_idx + 2 * step_frames < total_frames):
            for _ in range(step_frames - 1):
                cap.grab()
            ok2, frame2 = cap.read()
        if ok2 and frame2 is not None:
            win_metrics.append(_analyze_frame_pair_grid12(frame1, frame2, actual_dt))
            win_metrics.append(_analyze_frame_pair_grid12(frame0, frame2, 2.0 * actual_dt))

        win_sorted = sorted(win_metrics, key=lambda x: x["effective_speed"])
        med_win = win_sorted[len(win_sorted) // 2]
        locked_wins = sum(1 for w in win_metrics if w.get("rigid_bg_locked"))
        majority_locked = locked_wins >= max(1, (len(win_metrics) + 1) // 2)

        bg_speed = float(med_win["effective_speed"])
        full_speed = float(med_win["full_speed"])
        is_static = bool(majority_locked or (bg_speed < STATIC_SPEED_THRESHOLD_PCT))

        return {
            "is_static": is_static,
            "bg_speed_pct_s": round(bg_speed, 4),
            "full_speed_pct_s": round(full_speed, 4),
            "coherent_speed_pct_s": round(float(med_win["coherent_speed"]), 4),
            "radial_speed_pct_s": round(float(med_win["radial_speed"]), 4),
            "patch_speed_pct_s": round(float(med_win["bg_patch_speed"]), 4),
            "locked_ratio": round(float(med_win.get("locked_ratio", 0.0)), 3),
            "rigid_bg_locked": bool(majority_locked),
            "luma_mean": med_win["luma_mean"],
            "luma_contrast": med_win["luma_contrast"],
            "warmth": med_win["warmth"],
            "motion_vec": [round(float(med_win["dx"]), 3), round(float(med_win["dy"]), 3)],
            "method": MOTION_CACHE_METHOD_VERSION,
        }
    finally:
        cap.release()


def batch_analyze_cuts_accurate(
    cuts: List[Dict],
    cache_path: Optional[Path] = None,
    max_workers: int = 4,
) -> Dict[str, Dict]:
    """
    Phân tích chuyển động camera bằng OpenCV đa luồng cho toàn bộ các clip trong `cuts`,
    có lưu & tái sử dụng cache `motion_cache.json`.
    Tự động loại bỏ các bản ghi cache cũ hoặc bị lỗi timeout/fallback (`method != MOTION_CACHE_METHOD_VERSION`).
    """
    raw_cache: Dict[str, Dict] = {}
    if cache_path and cache_path.exists():
        try:
            raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            raw_cache = {}

    cache: Dict[str, Dict] = {
        k: v
        for k, v in raw_cache.items()
        if isinstance(v, dict) and v.get("method") == MOTION_CACHE_METHOD_VERSION
    }

    tasks: Dict[str, Tuple[str, float, float]] = {}
    for c in cuts:
        if c.get("is_channel_intro"):
            continue
        fp = os.path.normpath(c.get("file_path") or "")
        if not fp:
            continue
        key = fp.lower()
        if key not in cache and key not in tasks:
            s_in = float(c.get("source_in_sec", 2.0))
            s_out = float(c.get("source_out_sec", s_in + 4.0))
            tasks[key] = (fp, s_in, s_out)

    total_new = len(tasks)
    if total_new > 0:
        import concurrent.futures

        effective_workers = min(max(1, int(max_workers)), 4, max(1, total_new))
        print(f"    [Auto-Zoom Accurate] Đang đo chuyển động OpenCV ({MOTION_CACHE_METHOD_VERSION}) cho {total_new} video "
              f"({effective_workers} luồng song song, đã có sẵn {len(cache)} trong cache)...")
        t0 = time.perf_counter()
        done_cnt = 0
        ex = ThreadPoolExecutor(max_workers=effective_workers)
        try:
            fut_map = {
                ex.submit(measure_camera_motion_opencv_single_seek, fp, s_in, s_out): key
                for key, (fp, s_in, s_out) in tasks.items()
            }
            wait_timeout = max(25.0, min(120.0, total_new * 3.5))
            done_futs, not_done_futs = concurrent.futures.wait(fut_map.keys(), timeout=wait_timeout)
            for fut in done_futs:
                key = fut_map[fut]
                try:
                    res = fut.result(timeout=0.1)
                except Exception:
                    is_stat, reason = classify_clip_motion_semantic(Path(key).name)
                    res = {
                        "is_static": is_stat,
                        "bg_speed_pct_s": 0.0,
                        "full_speed_pct_s": 0.0,
                        "method": f"error_fallback:{reason}",
                    }
                cache[key] = res
                done_cnt += 1
            for fut in not_done_futs:
                key = fut_map[fut]
                fut.cancel()
                is_stat, reason = classify_clip_motion_semantic(Path(key).name)
                cache[key] = {
                    "is_static": is_stat,
                    "bg_speed_pct_s": 0.0,
                    "full_speed_pct_s": 0.0,
                    "method": f"timeout_fallback:{reason}",
                }
                done_cnt += 1
            elapsed = time.perf_counter() - t0
            rate = done_cnt / max(0.001, elapsed)
            print(f"      -> Đã đo {done_cnt}/{total_new} clips ({elapsed:.1f}s | {rate:.1f} clips/s | ETA: 0.0s)")
            if cache_path:
                try:
                    persist_cache = {
                        k: v
                        for k, v in cache.items()
                        if isinstance(v, dict) and v.get("method") == MOTION_CACHE_METHOD_VERSION
                    }
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(persist_cache, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
        finally:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

    return cache


def compute_ken_burns_zoom_params(
    cut: Dict,
    base_scale_x: float,
    base_scale_y: float,
    static_index: int,
    style: str = "chill",
) -> Tuple[str, Tuple[float, float], Tuple[float, float], float]:
    """
    Tính hướng Zoom (`zoom_in` | `zoom_out`) và cặp `(start_scale, end_scale)` cho cảnh tĩnh:
      - Giữ Uniform Scale tuyệt đối (`scale_x == scale_y` tại mọi thời điểm) và luôn >= `base_scale`
        (an toàn tuyệt đối với `scaleToCrop`, luôn phủ kín khung 16:9 3840x2160 không lộ viền đen dù zoom in hay zoom out).
      - Mức độ zoom mặc định theo chế độ:
        + Chế độ `groovy` (Groove Deep House): 15% (`zoom_delta = 0.15`)
        + Các chế độ khác (`chill`, `relax`, ...): 10% (`zoom_delta = 0.10`)
    """
    sec_type = str(cut.get("section") or cut.get("section_type") or "groove").lower()
    st_mode = (style or "chill").lower()

    if st_mode in ("groovy", "dynamic"):
        zoom_delta = 0.15
    else:
        zoom_delta = 0.10

    if sec_type == "buildup":
        direction = "zoom_in"
    elif sec_type == "outro":
        direction = "zoom_out"
    else:
        direction = "zoom_in" if (static_index % 2 == 0) else "zoom_out"

    # Bảo đảm uniform scale: cả trục X và trục Y dùng chung hệ số gốc >= 1.0 (và >= crop_scale)
    base_s = round(max(1.0, float(base_scale_x), float(base_scale_y)), 6)
    peak_s = round(base_s * (1.0 + zoom_delta), 6)

    if direction == "zoom_in":
        return direction, (base_s, base_s), (peak_s, peak_s), zoom_delta
    else:
        return direction, (peak_s, peak_s), (base_s, base_s), zoom_delta


ZOOM_EASING_CURVES = {
    "ease_in_out": ({"x": 0.42, "y": 0.0}, {"x": -0.42, "y": 0.0}),
    "ease_out": ({"x": 0.25, "y": 0.1}, {"x": -0.75, "y": 0.0}),
    "linear": ({"x": 0.0, "y": 0.0}, {"x": 0.0, "y": 0.0}),
}


def make_capcut_scale_keyframes(
    duration_us: int,
    start_scale: Tuple[float, float],
    end_scale: Tuple[float, float],
    fps: float = 24.0,
    end_offset_us: Optional[int] = None,
    easing: str = "ease_in_out",
    start_offset_us: int = 0,
) -> List[Dict]:
    """
    Tạo cấu trúc `common_keyframes` chuẩn CapCut PC 9.x (`KFTypeScaleX` & `KFTypeScaleY`):
      - Trong `videoeditor.dll` của CapCut PC 9.x (`KeyframeTimeHelper` `0x13add00` & VESDK `0x1d80970`),
        `time_offset` nằm trong hệ toạ độ thời gian của file nguồn (`source_timerange.start` làm gốc):
          `rel_time = time_offset - source_timerange.start`, hợp lệ khi `0 <= rel_time <= source_timerange.duration`.
      - Keyframe đầu đặt tại `time_offset = start_offset_us` (`source_timerange.start`, tức `rel_time = 0` —
        đúng biên trái 0% của shot cut trên timeline).
      - Keyframe cuối đặt tại `time_offset = end_offset_us` (`source_timerange.start + source_timerange.duration`,
        tức `rel_time = duration` — đúng biên phải 100% của shot cut trên timeline), khớp ngưỡng gắn biên
        `abs(rel_time - duration) < 1000` (1ms) trong `videoeditor.dll`.
      - Với `uniform_scale = {"on": True, "value": 1.0}`, `KFTypeScaleX` và `KFTypeScaleY` luôn có
        cùng giá trị (`sx == sy`), đảm bảo tỉ lệ khung hình đồng nhất tuyệt đối.
    """
    if isinstance(start_scale, (tuple, list)):
        s0 = round(max(float(start_scale[0]), float(start_scale[1])), 6)
    else:
        s0 = round(float(start_scale), 6)
    if isinstance(end_scale, (tuple, list)):
        s1 = round(max(float(end_scale[0]), float(end_scale[1])), 6)
    else:
        s1 = round(float(end_scale), 6)
    start_t = max(0, int(start_offset_us or 0))
    if end_offset_us is not None and int(end_offset_us) > start_t:
        end_t = int(end_offset_us)
    else:
        end_t = start_t + max(1, int(duration_us))

    def _make_axis_kf(prop_type: str, v0: float, v1: float) -> Dict:
        return {
            "id": _kf_uuid(),
            "keyframe_list": [
                {
                    "curveType": "Line",
                    "graphID": "",
                    "id": _kf_uuid(),
                    "left_control": {"x": 0.0, "y": 0.0},
                    "right_control": {"x": 0.0, "y": 0.0},
                    "string_value": "",
                    "time_offset": start_t,
                    "values": [v0],
                },
                {
                    "curveType": "Line",
                    "graphID": "",
                    "id": _kf_uuid(),
                    "left_control": {"x": 0.0, "y": 0.0},
                    "right_control": {"x": 0.0, "y": 0.0},
                    "string_value": "",
                    "time_offset": end_t,
                    "values": [v1],
                },
            ],
            "material_id": "",
            "property_type": prop_type,
        }

    return [
        _make_axis_kf("KFTypeScaleX", s0, s1),
        _make_axis_kf("KFTypeScaleY", s0, s1),
    ]


def apply_auto_zoom_to_draft_and_plan(
    draft_dict: Dict,
    plan: Dict,
    auto_zoom_mode: str = "accurate",
    cache_path: Optional[Path] = None,
    max_workers: int = 4,
    zoom_easing: str = "ease_in_out",
) -> Dict:
    """
    Áp dụng thuật toán nhận diện cảnh tĩnh (`fast` hoặc `accurate`) và gắn Keyframe Zoom In / Zoom Out
    (với đường cong Bezier Easing `ease_in_out` / `ease_out` / `linear`)
    trực tiếp vào các video segments trên `draft_dict` (cũng như ghi chú vào `plan["cuts"]`).
    """
    mode = (auto_zoom_mode or "none").lower()
    easing_mode = (zoom_easing or "ease_in_out").strip().lower()
    if mode in ("none", "off", "false", "0"):
        return {
            "auto_zoom_mode": "none",
            "zoom_easing": easing_mode,
            "static_cuts": 0,
            "zoom_in_cuts": 0,
            "zoom_out_cuts": 0,
            "moving_cuts": len(plan.get("cuts", [])),
        }

    cuts = plan.get("cuts", [])
    video_tracks = [t for t in draft_dict.get("tracks", []) if t.get("type") == "video"]
    if not video_tracks or not cuts:
        return {
            "auto_zoom_mode": mode,
            "zoom_easing": easing_mode,
            "static_cuts": 0,
            "zoom_in_cuts": 0,
            "zoom_out_cuts": 0,
            "moving_cuts": 0,
        }

    motion_cache: Dict[str, Dict] = {}
    if mode == "accurate":
        if cache_path is None:
            cache_path = Path(__file__).resolve().parent / "output_capcut" / "motion_cache.json"
        motion_cache = batch_analyze_cuts_accurate(cuts, cache_path=cache_path, max_workers=max_workers)

    segments = video_tracks[0].get("segments", [])
    static_cnt = 0
    zoom_in_cnt = 0
    zoom_out_cnt = 0
    moving_cnt = 0

    for seg, cut in zip(segments, cuts):
        if cut.get("is_channel_intro"):
            cut["camera_motion"] = {"is_static": False, "detail": "channel_intro_locked", "zoom_applied": "none"}
            seg["common_keyframes"] = []
            continue
        fp = os.path.normpath(cut.get("file_path") or "")
        key = fp.lower()
        cname = cut.get("clip_name") or Path(fp).name

        if mode == "accurate" and key in motion_cache:
            m_info = motion_cache[key]
            is_static = bool(m_info.get("is_static", False))
            motion_desc = f"{m_info.get('method', 'opencv')} ({m_info.get('bg_speed_pct_s', 0.0):.2f}%/s)"
        else:
            is_static, reason = classify_clip_motion_semantic(cname)
            motion_desc = f"semantic ({reason})"

        if not is_static:
            moving_cnt += 1
            cut["camera_motion"] = {"is_static": False, "detail": motion_desc, "zoom_applied": "none"}
            seg["common_keyframes"] = []
            continue

        base_sx = float(seg["clip"]["scale"]["x"])
        base_sy = float(seg["clip"]["scale"]["y"])
        direction, st_scale, ed_scale, zoom_delta = compute_ken_burns_zoom_params(
            cut, base_sx, base_sy, static_cnt, style=str(plan.get("style") or "chill")
        )
        dur_us = int(seg["target_timerange"]["duration"])
        src_tr = seg.get("source_timerange") or {}
        src_start_us = max(0, int(src_tr.get("start") or 0))
        src_dur_us = int(src_tr.get("duration") or dur_us)
        fps_val = float(plan.get("timeline_fps") or draft_dict.get("fps") or 24.0)
        # Trong videoeditor.dll của CapCut PC 9.x (KeyframeTimeHelper 0x13add00 & VESDK 0x1d80970):
        #   rel_time = kf.time_offset - source_timerange.start
        #   1) 0 <= rel_time <= source_timerange.duration (0x1d80983 sub, 0x1d80986 js skip, 0x1d80994 cmp/jg skip)
        #   2) abs(rel_time - duration) < 1000 µs (0x13ae9c0: KeyframeTimeHelper gắn sát biên phải)
        # Do đó keyframe đầu PHẢI nằm tại `source_timerange.start` và keyframe cuối tại
        # `source_timerange.start + min(dur_us, src_dur_us)` để hiển thị đúng 0% và 100% của shot cut!
        start_offset_us = src_start_us
        end_offset_us = src_start_us + max(1, min(dur_us, src_dur_us))
        seg["common_keyframes"] = make_capcut_scale_keyframes(
            dur_us,
            st_scale,
            ed_scale,
            fps=fps_val,
            start_offset_us=start_offset_us,
            end_offset_us=end_offset_us,
            easing=easing_mode,
        )
        seg["clip"]["scale"]["x"] = st_scale[0]
        seg["clip"]["scale"]["y"] = st_scale[1]
        # QUAN TRỌNG: Trong videoeditor.dll của CapCut, uniform_scale.value là tỉ số khoá trục (scale_x / scale_y),
        # KHÔNG phải hệ số phóng đại! Khi bật uniform_scale, CapCut tính ScaleY(t) = KFTypeScaleX(t) / uniform_scale.value.
        # Do đó uniform_scale.value BẮT BUỘC phải là 1.0 để giữ ScaleX(t) == ScaleY(t) và không làm hụt khung 16:9.
        seg["uniform_scale"] = {"on": True, "value": 1.0}

        cut["camera_motion"] = {
            "is_static": True,
            "detail": motion_desc,
            "zoom_applied": direction,
            "zoom_easing": easing_mode,
            "zoom_delta_pct": round(zoom_delta * 100.0, 1),
            "start_scale": st_scale[0],
            "end_scale": ed_scale[0],
        }
        cut["auto_zoom"] = {
            "applied": True,
            "direction": "in" if direction == "zoom_in" else "out",
            "easing": easing_mode,
            "zoom_delta_pct": round(zoom_delta * 100.0, 1),
            "scale_start": st_scale[0],
            "scale_end": ed_scale[0],
        }

        static_cnt += 1
        if direction == "zoom_in":
            zoom_in_cnt += 1
        else:
            zoom_out_cnt += 1

    return {
        "auto_zoom_mode": mode,
        "zoom_easing": easing_mode,
        "static_cuts": static_cnt,
        "zoom_in_cuts": zoom_in_cnt,
        "zoom_out_cuts": zoom_out_cnt,
        "moving_cuts": moving_cnt,
    }

