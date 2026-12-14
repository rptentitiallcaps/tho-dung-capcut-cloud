#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
plan_cuts.py — Lập Cut-List tự động theo Luật Nhịp Điệu Deep House (Beat / Bar / Phrase)
========================================================================================
Đầu vào:
  1. File `music_analysis.json` (từ `analyze_music.py`)
  2. Kho video source:
     - Quét từ thư mục ổ cứng (`--source-dir`)
     - Hoặc đọc từ danh sách Media Pool JSON (`--media-pool-json`)

Luật Cắt Nhịp Điệu Deep House (Deep House Rhythmic Editing Rules):
  - INTRO      : Cắt chậm mở không gian — 2 đến 4 bars (8 - 16 beats)
  - GROOVE     : Nhịp cuốn 4/4 ổn định — 1 đến 2 bars (4 - 8 beats) + 3+1 beat pickup cuối câu 4 bars
  - BUILDUP    : Tăng tốc nhịp cắt (Accelerating Montage): 1 bar (4b) -> 1/2 bar (2b) -> 1 beat sát Drop
  - DROP       : Năng lượng cao, bám Kick & Sub-bass: 1 bar (4b) xen kẽ 2+2 beats (half-bar syncopation)
  - BREAKDOWN  : Nghỉ nhịp sâu lắng — 2 đến 4 bars (8 - 16 beats)
  - OUTRO      : Giãn nhịp kết bài — 2 đến 4 bars (8 - 16 beats)
  Style `relax` (nhẹ nhàng, không transition): Groove/Intro/Breakdown/Outro 4 bars, Build-up 2-1-1 bars,
  Drop 2 bars, gom cảnh theo địa danh trong mỗi đoạn nhạc.
  Style `chill_relax` (MẶC ĐỊNH): luật relax cho Intro/Groove/Breakdown/Outro + luật chill cho Build-up/Drop,
  gom cảnh theo địa danh.

Chọn đoạn hình trong source: bỏ đầu/cuối footage (mặc định max(1s, 15%) mỗi đầu) và ưu tiên phần GIỮA clip.

Đầu ra:
  - File `cut_list.json` chứa danh sách từng cú cắt chính xác tới từng Frame trên Timeline & Source Clip,
    kèm gợi ý hiệu ứng chuyển cảnh (Transition), màu sắc phân đoạn (Clip Color) và Timeline Markers.

Cách dùng:
  python plan_cuts.py --music music_analysis.json --source-dir "path/to/videos" --output cut_list.json --fps 24 --style groovy
"""

from __future__ import annotations
import argparse
import json
import math
import os
import random
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".mxf", ".webm", ".m4v", ".mts"}

# Màu sắc chuẩn của DaVinci Resolve cho từng đoạn nhạc Deep House
SECTION_RESOLVE_COLORS = {
    "intro": "Blue",
    "groove": "Cyan",
    "buildup": "Yellow",
    "drop": "Red",
    "breakdown": "Purple",
    "outro": "Green",
}

CLIP_RESOLVE_COLORS = {
    "intro": "Blue",
    "groove": "Teal",
    "buildup": "Yellow",
    "drop": "Orange",
    "breakdown": "Violet",
    "outro": "Green",
}


# ═════════════════════════════════════════════════════════════════════════════
# 1. QUÉT KHO VIDEO SOURCE (Từ Folder ổ cứng hoặc JSON Media Pool)
# ═════════════════════════════════════════════════════════════════════════════

def probe_video_file(video_path: Path) -> Optional[Dict]:
    """Đọc metadata của file video (fps, frames, duration, width, height) bằng PyAV hoặc OpenCV (có LRU Cache < 10MB)."""
    try:
        from media_cache import get_cached_video_probe, put_cached_video_probe
        cached_info = get_cached_video_probe(video_path)
        if cached_info is not None:
            return cached_info
    except Exception:
        put_cached_video_probe = None  # type: ignore

    # Ưu tiên 1: PyAV (av)
    try:
        import av
        container = av.open(str(video_path))
        v_streams = [s for s in container.streams if s.type == "video"]
        if not v_streams:
            container.close()
            return None
        vs = v_streams[0]
        fps = float(vs.average_rate or vs.base_rate or 24.0)
        width = int(vs.width or 1920)
        height = int(vs.height or 1080)
        if vs.duration and vs.time_base:
            duration = float(vs.duration * vs.time_base)
        elif container.duration:
            duration = float(container.duration) / 1_000_000.0
        else:
            duration = 0.0
        frames = int(vs.frames) if vs.frames and vs.frames > 0 else int(round(duration * fps))
        if duration <= 0.0 and frames > 0:
            duration = frames / fps
        container.close()
        if duration <= 0.1 or frames <= 2:
            return None
        if put_cached_video_probe is not None:
            try:
                put_cached_video_probe(video_path, duration, width, height, fps=fps, frames=frames)
            except Exception:
                pass
        return {
            "name": video_path.name,
            "file_path": str(video_path.resolve()),
            "fps": round(fps, 3),
            "frames": frames,
            "duration": round(duration, 4),
            "width": width,
            "height": height,
        }
    except Exception:
        pass

    # Ưu tiên 2: OpenCV (cv2)
    try:
        import cv2
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return None
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1080)
        cap.release()
        if fps <= 0:
            fps = 24.0
        duration = frames / fps if frames > 0 else 0.0
        if duration <= 0.1 or frames <= 2:
            return None
        if put_cached_video_probe is not None:
            try:
                put_cached_video_probe(video_path, duration, width, height, fps=fps, frames=frames)
            except Exception:
                pass
        return {
            "name": video_path.name,
            "file_path": str(video_path.resolve()),
            "fps": round(fps, 3),
            "frames": frames,
            "duration": round(duration, 4),
            "width": width,
            "height": height,
        }
    except Exception:
        return None


def extract_relative_folder_path(
    file_path: str,
    source_roots: Optional[List[str]] = None,
    bin_name: str = "",
) -> str:
    """
    Trích xuất đường dẫn cây thư mục con tương đối so với thư mục gốc (ví dụ: 'BALI', 'BORA BORA'
    hoặc 'EUROPE/SPAIN/IBIZA') để tái tạo đúng cấu trúc thư mục gốc khi import vào Media Bin.
    """
    norm_fp = (file_path or "").replace("\\", "/").rstrip("/")
    if norm_fp and source_roots:
        for sroot in source_roots:
            if not sroot:
                continue
            norm_root = sroot.replace("\\", "/").rstrip("/")
            if norm_fp.lower().startswith(norm_root.lower() + "/"):
                rel = norm_fp[len(norm_root) + 1 :]
                parts = [p for p in rel.split("/")[:-1] if p]
                if parts:
                    return "/".join(parts)
                root_base = norm_root.split("/")[-1].strip().rstrip(":")
                return root_base or "Source"

    if norm_fp:
        low = norm_fp.lower()
        for marker in ("/mkt1 source/",):
            idx = low.find(marker)
            if idx != -1:
                rel = norm_fp[idx + len(marker) :]
                parts = [p for p in rel.split("/")[:-1] if p]
                if parts:
                    return "/".join(parts)
        parts = [p for p in norm_fp.split("/")[:-1] if p]
        if parts:
            return parts[-1]

    if bin_name:
        b_parts = [p.strip() for p in bin_name.replace("\\", "/").split("/") if p.strip()]
        if len(b_parts) > 1 and b_parts[0].upper() in ("SOURCE", "MKT1", "MKT1 SOURCE"):
            return "/".join(b_parts[1:]).upper()
        if b_parts:
            return b_parts[-1].upper()
    return ""


def catalog_from_clip_list(
    raw_list: List[Dict],
    min_duration: float = 2.0,
    seen: Optional[set] = None,
    source_roots: Optional[List[str]] = None,
) -> List[Dict]:
    """
    Chuẩn hóa danh sách clip xuất từ Media Pool (media_pool_clips.json / timeline_context.json)
    thành catalog dùng cho planner. Giữ lại `media_id` và `relative_folder` (cây thư mục gốc).
    """
    seen = seen if seen is not None else set()
    out: List[Dict] = []
    norm_roots = [r.replace("\\", "/").rstrip("/").lower() for r in (source_roots or []) if r]
    for item in raw_list:
        if item.get("online") is False:
            continue
        fpath = item.get("file_path") or item.get("path") or ""
        if norm_roots and fpath:
            n_fp = fpath.replace("\\", "/").lower()
            if not any(n_fp.startswith(nr + "/") or n_fp == nr for nr in norm_roots):
                continue
        name = item.get("name") or Path(fpath).name
        fps = float(item.get("fps") or 24.0)
        frames = int(item.get("frames") or 0)
        duration = float(item.get("duration_sec") or item.get("duration") or (frames / fps if frames > 0 else 0.0))
        if frames <= 0 and duration > 0:
            frames = max(1, int(round(duration * fps)))
        if duration < min_duration or frames <= 0:
            continue
        key = item.get("media_id") or (fpath.lower() if fpath else name.lower())
        if key in seen:
            continue
        seen.add(key)
        bin_name = item.get("bin_name", "")
        rel_folder = item.get("relative_folder") or bin_name or extract_relative_folder_path(
            fpath, source_roots=source_roots, bin_name=bin_name
        )
        out.append({
            "media_id": item.get("media_id", ""),
            "name": name,
            "file_path": fpath,
            "fps": round(fps, 3),
            "frames": frames,
            "duration": round(duration, 4),
            "width": int(item.get("width") or 1920),
            "height": int(item.get("height") or 1080),
            "bin_name": bin_name or rel_folder,
            "relative_folder": rel_folder,
        })
    if not out and min_duration > 0.2 and raw_list:
        return catalog_from_clip_list(
            raw_list,
            min_duration=0.2,
            seen=seen,
            source_roots=source_roots,
        )
    return out


def load_source_catalog(
    source_dirs: Optional[List[str]] = None,
    media_pool_json: Optional[str] = None,
    min_duration: float = 2.0,
) -> List[Dict]:
    """
    Tập hợp danh sách các video clips khả dụng từ thư mục và/hoặc file JSON Media Pool.
    Bảo toàn cấu trúc cây thư mục gốc (`relative_folder`) của từng footage.
    """
    catalog: List[Dict] = []
    seen_paths = set()

    # 1. Đọc từ file JSON Media Pool (nếu có)
    if media_pool_json and os.path.exists(media_pool_json):
        with open(media_pool_json, "r", encoding="utf-8") as f:
            raw_list = json.load(f)
        if isinstance(raw_list, dict):
            raw_list = raw_list.get("clips", [])
        catalog.extend(
            catalog_from_clip_list(
                raw_list,
                min_duration=min_duration,
                seen=seen_paths,
                source_roots=source_dirs,
            )
        )

    # 2. Quét từ các thư mục ổ cứng
    if source_dirs and not catalog:
        for sdir in source_dirs:
            root = Path(sdir)
            if not root.exists():
                continue
            files = [root] if root.is_file() else sorted(root.rglob("*"))
            for fp in files:
                if fp.is_file() and fp.suffix.lower() in VIDEO_EXTENSIONS:
                    key = str(fp.resolve()).lower()
                    if key in seen_paths:
                        continue
                    info = probe_video_file(fp)
                    if info and info["duration"] >= min_duration:
                        if root.is_dir():
                            rel_parts = fp.relative_to(root).parts
                            root_folder_name = root.name.strip().rstrip(":") or fp.parent.name.strip().rstrip(":") or "Source"
                            rel_folder = "/".join(rel_parts[:-1]) if len(rel_parts) > 1 else root_folder_name
                            info["relative_folder"] = rel_folder
                            if not info.get("bin_name"):
                                info["bin_name"] = rel_parts[0] if len(rel_parts) > 1 else root_folder_name
                        seen_paths.add(key)
                        catalog.append(info)

    if not catalog and min_duration > 0.2:
        return load_source_catalog(
            source_dirs=source_dirs,
            media_pool_json=media_pool_json,
            min_duration=0.2,
        )

    if not catalog:
        raise RuntimeError(
            "Không tìm thấy video source nào đủ điều kiện! "
            "Hãy kiểm tra lại đường dẫn `--source-dir` hoặc `--media-pool-json`."
        )

    return catalog


# ═════════════════════════════════════════════════════════════════════════════
# 2. LUẬT CẮT NHỊP ĐIỆU DEEP HOUSE (Deep House Rhythmic Cut Generator)
# ═════════════════════════════════════════════════════════════════════════════

def _hold_pattern(n: int, unit: int = 4) -> List[int]:
    """Chia n bars thành các cảnh `unit` bars (tối thiểu 2 bars/cảnh); dư 1 bar gộp vào cảnh trước."""
    if n <= 0:
        return []
    if n <= unit:
        return [n]
    k, r = divmod(n, unit)
    pat = [unit] * k
    if r == 1:
        pat[-1] += 1
    elif r >= 2:
        pat.append(r)
    return pat


def _chill_groove_pattern(n: int) -> List[int]:
    """
    Nhịp cắt Groove cho chế độ `chill`: chủ đạo 4 bars/cảnh (16 beats) trôi êm theo câu nhạc;
    nếu đoạn Groove dài (>= 8 bars), 4 bars cuối chuyển nhịp `2 + 2` bars nhẹ nhàng dẫn sang đoạn tiếp theo.
    Tối thiểu mỗi shot là 2 bars (8 beats).
    """
    if n <= 0:
        return []
    if n < 8:
        return _hold_pattern(n, 4)
    out = _hold_pattern(n - 4, 4)
    out.extend([2, 2])
    return out


def _chill_drop_pattern(n: int) -> List[int]:
    """
    Nhịp cắt Drop cho chế độ `chill`: chu kỳ `4 - 2 - 2` bars (16 -> 8 -> 8 phách, tương ứng tỷ lệ 2-1-1
    với đơn vị tối thiểu 2 bars/shot), giúp mở câu Drop sâu lắng (4 bars) rồi chuyển nhịp 2 + 2 bars
    mượt mà, tuyệt đối không có shot 1 bar chuyển đột ngột.
    """
    if n <= 0:
        return []
    out: List[int] = []
    rem = n
    while rem >= 8:
        out.extend([4, 2, 2])
        rem -= 8
    if rem >= 6:
        out.extend([2, 2, rem - 4])
    elif rem >= 4:
        out.extend([2, rem - 2])
    elif rem >= 2:
        out.append(rem)
    elif rem == 1:
        if out:
            out[-1] += 1
        else:
            out.append(1)
    return out


def _chill_buildup_pattern(n: int) -> List[int]:
    """
    Build-up cho chế độ `chill`: dùng 1 shot duy nhất (với cú máy dynamic) cho toàn bộ 8 bars
    (hoặc trọn đoạn buildup nếu <= 10 bars; nếu dài hơn thì chia theo cụm 8 bars).
    """
    if n <= 0:
        return []
    if n <= 10:
        return [n]
    return _hold_pattern(n, 8)


def _groovy_buildup_pattern(n: int) -> List[int]:
    """
    Build-up nhẹ nhàng cho chế độ `groovy`: chu kỳ `4 - 2 - 2` bars (cho đoạn 8 bars) hoặc `2 + 2` bars
    (tối thiểu 2 bars / 8 beats mỗi cảnh, cắt đúng phách đầu khuông nhạc đôi, không cắt 1 bar).
    """
    if n <= 0:
        return []
    out: List[int] = []
    rem = n
    while rem >= 8:
        out.extend([4, 2, 2])
        rem -= 8
    while rem >= 4:
        out.extend([2, 2])
        rem -= 4
    if rem >= 2:
        out.append(rem)
    elif rem == 1:
        if out:
            out[-1] += 1
        else:
            out.append(1)
    return out


def _enforce_min_two_bars(windows: List[Dict], total_dur: float) -> List[Dict]:
    """
    Đảm bảo mọi cửa sổ cắt của chế độ Deep House (`chill`, `groovy`) đều có thời lượng tối thiểu 2 bars
    (`beats_count >= 8`). Nếu có đoạn lẻ 1 bar (`beats_count < 8`), tự động gộp vào cảnh liền kề.
    """
    if len(windows) <= 1:
        return windows
    merged: List[Dict] = []
    for w in windows:
        if merged and int(w.get("beats_count", 8)) < 8 and not w.get("require_dynamic_camera"):
            prev = merged[-1]
            prev["end"] = w["end"]
            prev["beats_count"] = int(prev.get("beats_count", 8)) + int(w.get("beats_count", 4))
            continue
        merged.append(dict(w))
    if len(merged) >= 2 and int(merged[0].get("beats_count", 8)) < 8 and not merged[0].get("require_dynamic_camera"):
        first = merged.pop(0)
        merged[0]["start"] = first["start"]
        merged[0]["bar_index"] = first["bar_index"]
        merged[0]["beats_count"] = int(first.get("beats_count", 4)) + int(merged[0].get("beats_count", 8))
    if merged:
        merged[0]["start"] = 0.0
        merged[-1]["end"] = round(total_dur, 4)
        for a, b in zip(merged, merged[1:]):
            a["end"] = b["start"]
    return merged


CHILL_RULES = {
    "intro": ("INTRO Smooth Hold", lambda n: _hold_pattern(n, 4)),
    "groove": ("GROOVE Smooth Phrase Hold", _chill_groove_pattern),
    "breakdown": ("BREAKDOWN Smooth Hold", lambda n: _hold_pattern(n, 4)),
    "outro": ("OUTRO Smooth Hold", lambda n: _hold_pattern(n, 4)),
    "buildup": ("BUILD-UP Dynamic One-Shot", _chill_buildup_pattern),
    "drop": ("DROP Smooth 4-2-2 Rhythm", _chill_drop_pattern),
}


def generate_chill_cut_windows(music_data: Dict, max_duration: Optional[float] = None) -> List[Dict]:
    """
    Chế độ `chill` (Deep House Chill — mượt mà, nhẹ nhàng, thư giãn, tối thiểu 2 bars/shot):
      * Intro / Breakdown / Outro : 4 bars/cảnh (trọn 1 câu nhạc 16 beats, chuyển cảnh êm)
      * Groove                    : 4 bars/cảnh chủ đạo, cuối câu chuyển 2 + 2 bars nhẹ nhàng
      * Build-up                  : 1 shot duy nhất với cú máy dynamic cho toàn bộ 8 bars (`require_dynamic_camera=True`)
      * Drop                      : Nhịp 4 - 2 - 2 bars (16 -> 8 -> 8 beats lặp lại mượt mà, không có shot 1 bar)
      * Phần nhạc dạo trước ô nhịp đầu được gộp vào cảnh đầu tiên
    Mỗi cửa sổ mang khóa `group` = chỉ số đoạn nhạc (dùng cho gom cảnh theo địa danh).
    """
    total = float(music_data["duration"])
    if max_duration is not None:
        total = min(total, float(max_duration))
    bars = [b for b in music_data["bars"] if b["start"] < total - 0.1]
    if not bars:
        raise ValueError("Không có ô nhịp (bar) nào trong phạm vi thời lượng yêu cầu.")

    groups: List[List] = []
    for b in bars:
        sec = b.get("section", "groove")
        if groups and groups[-1][0] == sec:
            groups[-1][1].append(b)
        else:
            groups.append([sec, [b]])

    windows: List[Dict] = []
    for gi, (sec, bl) in enumerate(groups):
        reason, rule = CHILL_RULES.get(sec, CHILL_RULES["groove"])
        idx = 0
        for span in rule(len(bl)):
            chunk = bl[idx : idx + span]
            idx += span
            is_buildup_oneshot = (sec == "buildup")
            windows.append({
                "start": round(float(chunk[0]["start"]), 4),
                "end": round(min(total, float(chunk[-1]["end"])), 4),
                "section": sec,
                "bar_index": int(chunk[0]["bar_index"]),
                "beats_count": 4 * span,
                "cut_reason": (
                    f"{reason} ({span} Bars Dynamic Camera)"
                    if is_buildup_oneshot
                    else f"{reason} ({span} Bar{'s' if span > 1 else ''})"
                ),
                "energy": round(sum(c["rms_energy"] for c in chunk) / len(chunk), 4),
                "transition_hint": "Hard Cut (Bar Downbeat)",
                "group": gi,
                "require_dynamic_camera": is_buildup_oneshot,
            })
    return _enforce_min_two_bars(windows, total)


def generate_chill_relax_cut_windows(music_data: Dict, max_duration: Optional[float] = None) -> List[Dict]:
    """Alias tương thích ngược cho chế độ `chill`."""
    return generate_chill_cut_windows(music_data, max_duration=max_duration)


# ═════════════════════════════════════════════════════════════════════════════
# 2B. LUẬT CẮT NHẠC RELAX CHUYÊN BIỆT (Ambient / Sóng âm / Relax — Range 8s - 20s)
# ═════════════════════════════════════════════════════════════════════════════

RELAX_MIN_SHOT_SEC = 8.0
RELAX_MAX_SHOT_SEC = 20.0

RELAX_WAVE_TARGET_SEC = {
    "intro": (12.5, 8.0, 20.0, "INTRO Ambient Opening (Wave Breath)"),
    "breakdown": (13.5, 8.0, 20.0, "AMBIENT CALM Deep Hold (Wave Valley)"),
    "groove": (11.5, 8.0, 20.0, "AMBIENT FLOW Phrase Hold (Wave Swell)"),
    "buildup": (10.0, 8.0, 18.0, "AMBIENT RISE Gentle Lift (Harmonic Swell)"),
    "drop": (9.5, 8.0, 16.0, "EMOTIONAL PEAK Grand Swell (Ambient Climax)"),
    "outro": (13.5, 8.0, 20.0, "OUTRO Fading Resonance (Long Hold)"),
}


def generate_wave_relax_cut_windows(
    music_data: Dict,
    mode: str = "relax",
    max_duration: Optional[float] = None,
    max_clip_duration: Optional[float] = None,
) -> List[Dict]:
    """
    Luật cắt chuyên biệt cho Chế độ Nhạc Relax (`relax` — Ambient / Sóng âm):
      1. Thời lượng tối thiểu của 1 shot là 8.0s, phạm vi 8.0s - 20.0s (tuyệt đối không chuyển cảnh sớm < 8.0s):
         - Intro / Outro       : 8.0s - 20.0s / cảnh (mục tiêu ~12.5s - 13.5s)
         - Calm Wave (Lắng)    : 8.0s - 20.0s / cảnh (mục tiêu ~13.5s)
         - Melody Flow (Chính) : 8.0s - 20.0s / cảnh (mục tiêu ~11.5s)
         - Crescendo (Dâng)    : 8.0s - 18.0s / cảnh (mục tiêu ~10.0s)
         - Emotional Peak      : 8.0s - 16.0s / cảnh (mục tiêu ~9.5s)
      2. Điểm đặt nhát cắt (Cut Snapping):
         - Bắt dính vào Đáy sóng âm (`wave_valleys`) trong bán kính ±1.4s (hoặc đầu ô nhịp gần nhất),
           giúp cảnh mới mở ra đúng chân con sóng âm tiếp theo.
      3. Gom nhóm địa danh (`group`) theo từng chương/phân đoạn cảm xúc.
    """
    total = float(music_data["duration"])
    if max_duration is not None:
        total = min(total, float(max_duration))
    bars = [b for b in music_data.get("bars", []) if b["start"] < total - 0.1]
    if not bars:
        raise ValueError("Không có dữ liệu nhịp/sóng âm trong phạm vi thời lượng yêu cầu.")

    valleys = [float(v["time"]) for v in music_data.get("wave_valleys", []) if 0.5 < float(v["time"]) < total - 0.5]
    onsets = [
        (float(p["time"]), float(p.get("strength", 0.5)))
        for p in music_data.get("onset_peaks", [])
        if 0.5 < float(p["time"]) < total - 0.5
    ]
    bar_starts = [float(b["start"]) for b in bars]
    bpm = max(40.0, float(music_data.get("bpm", 72.0)))
    beat_dur = 60.0 / bpm

    eff_max_cap = RELAX_MAX_SHOT_SEC
    if max_clip_duration is not None and max_clip_duration >= RELAX_MIN_SHOT_SEC + 0.2:
        eff_max_cap = min(RELAX_MAX_SHOT_SEC, max(RELAX_MIN_SHOT_SEC + 0.5, float(max_clip_duration) - 0.15))

    def _snap_cut_time(t_target: float, lo_bound: float, hi_bound: float) -> float:
        cand_valleys = [
            v for v in valleys
            if max(lo_bound, t_target - 1.45) <= v <= min(hi_bound, t_target + 1.45)
        ]
        if cand_valleys:
            best_v = min(cand_valleys, key=lambda v: abs(v - t_target))
            return round(best_v, 4)

        cand_bars = [b for b in bar_starts if lo_bound <= b <= hi_bound]
        if cand_bars:
            return round(min(cand_bars, key=lambda b: abs(b - t_target)), 4)
        return round(min(max(t_target, lo_bound), hi_bound), 4)

    # Gom các bars liên tiếp theo Section; nếu một section quá ngắn (< 8.0s), gộp vào section liền kề
    raw_groups: List[List] = []
    for b in bars:
        sec = b.get("section", "groove")
        if raw_groups and raw_groups[-1][0] == sec:
            raw_groups[-1][1].append(b)
        else:
            raw_groups.append([sec, [b]])

    groups: List[List] = []
    for sec, bl in raw_groups:
        s_st = 0.0 if not groups else float(bl[0]["start"])
        s_ed = min(total, float(bl[-1]["end"]))
        if groups and (s_ed - s_st) < RELAX_MIN_SHOT_SEC:
            groups[-1][1].extend(bl)
        else:
            groups.append([sec, list(bl)])
    if len(groups) >= 2:
        first_dur = float(groups[0][1][-1]["end"]) - 0.0
        if first_dur < RELAX_MIN_SHOT_SEC:
            groups[1][1] = groups[0][1] + groups[1][1]
            groups.pop(0)

    windows: List[Dict] = []
    for gi, (sec, bl) in enumerate(groups):
        sec_start = 0.0 if gi == 0 else float(bl[0]["start"])
        sec_end = round(total, 4) if gi == len(groups) - 1 else min(total, float(bl[-1]["end"]))
        sec_dur = max(0.1, sec_end - sec_start)

        target_s, min_s, max_s, reason_label = RELAX_WAVE_TARGET_SEC.get(
            sec, RELAX_WAVE_TARGET_SEC["groove"]
        )
        min_s = max(RELAX_MIN_SHOT_SEC, float(min_s))
        max_s = max(min_s + 0.5, min(float(max_s), eff_max_cap))
        target_s = min(max(float(target_s), min_s + 0.5), max_s)

        n_cuts = max(1, int(round(sec_dur / target_s)))
        step_s = sec_dur / float(n_cuts)
        while n_cuts > 1 and step_s < min_s:
            n_cuts -= 1
            step_s = sec_dur / float(n_cuts)
        while step_s > max_s and (sec_dur / float(n_cuts + 1)) >= min_s:
            n_cuts += 1
            step_s = sec_dur / float(n_cuts)

        ideal_points = [sec_start + (i + 1) * step_s for i in range(n_cuts - 1)]

        cut_points = [sec_start]
        for idx_pt, t_ideal in enumerate(ideal_points):
            prev_t = cut_points[-1]
            remaining_cuts = n_cuts - idx_pt - 1
            lo_b = prev_t + min_s
            hi_b = sec_end - remaining_cuts * min_s
            if hi_b <= lo_b:
                snapped = round(lo_b, 4)
            else:
                snapped = _snap_cut_time(t_ideal, lo_b, hi_b)
            cut_points.append(snapped)
        cut_points.append(sec_end)

        for c_i in range(len(cut_points) - 1):
            w_st = round(cut_points[c_i], 4)
            w_ed = round(cut_points[c_i + 1], 4)
            if w_ed - w_st < 0.5:
                continue
            sub_bars = [b for b in bl if float(b["end"]) > w_st and float(b["start"]) < w_ed] or [bl[0]]
            avg_e = sum(float(b["rms_energy"]) for b in sub_bars) / len(sub_bars)
            dur_w = w_ed - w_st
            windows.append({
                "start": w_st,
                "end": w_ed,
                "section": sec,
                "bar_index": int(sub_bars[0]["bar_index"]),
                "beats_count": round(dur_w / beat_dur, 1),
                "cut_reason": f"{reason_label} [Wave Valley {dur_w:.1f}s]",
                "energy": round(avg_e, 4),
                "transition_hint": "Cross Dissolve (24f / 1.00s)",
                "group": gi,
            })

    # Hậu kiểm nghiêm ngặt: gộp mọi cửa sổ < 8.0s vào cửa sổ liền kề để đảm bảo 100% cảnh >= 8.0s
    if windows:
        windows[0]["start"] = 0.0
        windows[-1]["end"] = round(total, 4)
        for a, b in zip(windows, windows[1:]):
            a["end"] = b["start"]

        i = 0
        while i < len(windows) and len(windows) > 1:
            dur_i = float(windows[i]["end"]) - float(windows[i]["start"])
            if dur_i < RELAX_MIN_SHOT_SEC - 1e-3:
                if i > 0 and (
                    i == len(windows) - 1
                    or (float(windows[i - 1]["end"]) - float(windows[i - 1]["start"]))
                    <= (float(windows[i + 1]["end"]) - float(windows[i + 1]["start"]))
                ):
                    windows[i - 1]["end"] = windows[i]["end"]
                    new_d = float(windows[i - 1]["end"]) - float(windows[i - 1]["start"])
                    windows[i - 1]["beats_count"] = round(new_d / beat_dur, 1)
                    windows.pop(i)
                    i -= 1
                else:
                    windows[i + 1]["start"] = windows[i]["start"]
                    new_d = float(windows[i + 1]["end"]) - float(windows[i + 1]["start"])
                    windows[i + 1]["beats_count"] = round(new_d / beat_dur, 1)
                    windows.pop(i)
            else:
                i += 1

    return windows


def generate_deep_house_cut_windows(
    music_data: Dict,
    style: str = "chill",
    max_duration: Optional[float] = None,
    max_clip_duration: Optional[float] = None,
) -> List[Dict]:
    """
    Sinh danh sách các khoảng thời gian cắt `[start_sec, end_sec]`.

    3 Chế độ dựng chuẩn:
      - `chill`  (Deep House Chill — MẶC ĐỊNH):
                 Intro/Groove/Breakdown/Outro 4 bars, Build-up 1 shot dynamic 8 bars, Drop nhịp 2 - 1 - 1 bars.
      - `groovy` (Deep House Groovy — Nhịp nhàng, lôi cuốn vừa phải):
                 Intro/Breakdown/Outro 4 bars, Groove 2 bars (điểm xuyết 1+1 bar cuối câu),
                 Build-up nhịp 2 - 1 - 1 bars, Drop 1 - 2 bars mượt mà.
      - `relax`  (Ambient / Sóng Âm Relax):
                 Cắt theo đáy sóng âm (`wave_valleys`), thời lượng tối thiểu 8.0s/shot, range 8.0s - 20.0s.
    """
    norm_style = (style or "chill").strip().lower()
    if norm_style in ("relax", "wave_relax", "classical_relax"):
        return generate_wave_relax_cut_windows(
            music_data,
            mode="relax",
            max_duration=max_duration,
            max_clip_duration=max_clip_duration,
        )
    if norm_style in ("chill", "chill_relax"):
        return generate_chill_cut_windows(music_data, max_duration=max_duration)

    bars = music_data["bars"]
    bpm = float(music_data["bpm"])
    beat_dur = 60.0 / bpm
    total_dur = float(music_data["duration"])
    if max_duration is not None:
        total_dur = min(total_dur, float(max_duration))

    # Lọc các bars nằm trong phạm vi max_duration
    active_bars = [b for b in bars if b["start"] < total_dur - 0.1]
    if not active_bars:
        raise ValueError("Không có ô nhịp (bar) nào trong phạm vi thời lượng yêu cầu.")

    cut_windows: List[Dict] = []

    # Nếu có đoạn nhạc dạo trước Bar 0 dài hơn 1.0s thì tạo 1 cú cắt mở màn
    first_bar_start = float(active_bars[0]["start"])
    if first_bar_start >= 1.0:
        cut_windows.append({
            "start": 0.0,
            "end": round(first_bar_start, 4),
            "section": "intro",
            "bar_index": 0,
            "beats_count": round(first_bar_start / beat_dur, 1),
            "cut_reason": "Pre-bar Intro",
            "energy": float(active_bars[0]["rms_energy"]),
            "transition_hint": "Fade In (12f)",
        })

    # Gom các bars liên tiếp theo từng Section để xử lý nhịp cắt đồng bộ theo Phrase
    sections_grouped: List[Tuple[str, List[Dict]]] = []
    for b in active_bars:
        sec = b.get("section", "groove")
        if not sections_grouped or sections_grouped[-1][0] != sec:
            sections_grouped.append((sec, [b]))
        else:
            sections_grouped[-1][1].append(b)

    for gi, (sec_type, sec_bars) in enumerate(sections_grouped):
        n_sec_bars = len(sec_bars)
        idx = 0

        # Chế độ groovy ở đoạn buildup: dùng nhịp 2 - 1 - 1 bars nhẹ nhàng thay vì cắt dồn dập từng beat
        if sec_type == "buildup" and norm_style != "dynamic":
            bu_spans = _groovy_buildup_pattern(n_sec_bars)
            for span_bars in bu_spans:
                if idx >= n_sec_bars:
                    break
                bar = sec_bars[idx]
                b_start = float(bar["start"])
                if b_start >= total_dur:
                    break
                end_bar = sec_bars[min(n_sec_bars - 1, idx + span_bars - 1)]
                w_end = min(total_dur, float(end_bar["end"]))
                avg_e = sum(x["rms_energy"] for x in sec_bars[idx : idx + span_bars]) / span_bars
                cut_windows.append({
                    "start": round(b_start, 4),
                    "end": round(w_end, 4),
                    "section": sec_type,
                    "bar_index": int(bar["bar_index"]),
                    "beats_count": span_bars * 4,
                    "cut_reason": f"BUILD-UP Smooth Lift ({span_bars} Bar{'s' if span_bars > 1 else ''} / {span_bars*4} Beats)",
                    "energy": round(avg_e, 4),
                    "transition_hint": "Hard Cut (Bar Downbeat)",
                    "group": gi,
                })
                idx += span_bars
            continue

        while idx < n_sec_bars:
            bar = sec_bars[idx]
            b_start = float(bar["start"])
            if b_start >= total_dur:
                break

            remaining_bars = n_sec_bars - idx

            # ── 1. INTRO / BREAKDOWN / OUTRO: Nhịp thở dài 4 bars (16 beats), cuối Breakdown điểm 2+2 bars ──
            if sec_type in ("intro", "breakdown", "outro"):
                if sec_type == "breakdown" and remaining_bars == 4 and n_sec_bars >= 8:
                    span_bars = 2
                elif remaining_bars >= 6:
                    span_bars = 4
                elif remaining_bars == 5:
                    span_bars = 3
                elif remaining_bars == 4:
                    span_bars = 4
                else:
                    span_bars = remaining_bars

                end_bar = sec_bars[idx + span_bars - 1]
                w_end = min(total_dur, float(end_bar["end"]))
                avg_e = sum(x["rms_energy"] for x in sec_bars[idx : idx + span_bars]) / span_bars
                cut_windows.append({
                    "start": round(b_start, 4),
                    "end": round(w_end, 4),
                    "section": sec_type,
                    "bar_index": int(bar["bar_index"]),
                    "beats_count": span_bars * 4,
                    "cut_reason": f"{sec_type.upper()} Smooth Hold ({span_bars} Bars / {span_bars*4} Beats)",
                    "energy": round(avg_e, 4),
                    "transition_hint": "Hard Cut (Downbeat)",
                    "group": gi,
                })
                idx += span_bars

            # ── 2. GROOVE (Main Verse): Tối thiểu 2 bars (8 beats), phối nhịp 4 - 2 - 2 hoặc 2 - 2 - 2 - 2 êm ái ──
            elif sec_type == "groove":
                if (idx % 8 == 0) and remaining_bars >= 6 and float(bar["rms_energy"]) < 0.48:
                    span_bars = 4
                    reason_g = "GROOVE Calm Phrase Hold (4 Bars / 16 Beats)"
                elif remaining_bars == 3:
                    span_bars = 3
                    reason_g = "GROOVE Phrase Hold (3 Bars / 12 Beats)"
                elif remaining_bars >= 2:
                    span_bars = 2
                    reason_g = "GROOVE Smooth Flow (2 Bars / 8 Beats)"
                else:
                    span_bars = 1
                    reason_g = "GROOVE Flow"

                end_bar = sec_bars[idx + span_bars - 1]
                w_end = min(total_dur, float(end_bar["end"]))
                avg_e = sum(x["rms_energy"] for x in sec_bars[idx : idx + span_bars]) / span_bars
                cut_windows.append({
                    "start": round(b_start, 4),
                    "end": round(w_end, 4),
                    "section": sec_type,
                    "bar_index": int(bar["bar_index"]),
                    "beats_count": span_bars * 4,
                    "cut_reason": reason_g,
                    "energy": round(avg_e, 4),
                    "transition_hint": "Hard Cut (Bar Downbeat)",
                    "group": gi,
                })
                idx += span_bars

            # ── 3. BUILD-UP: Tối thiểu 2 bars (8 beats) ──
            elif sec_type == "buildup":
                span_bars = 2 if remaining_bars >= 2 else 1
                end_bar = sec_bars[idx + span_bars - 1]
                w_end = min(total_dur, float(end_bar["end"]))
                avg_e = sum(x["rms_energy"] for x in sec_bars[idx : idx + span_bars]) / span_bars
                cut_windows.append({
                    "start": round(b_start, 4),
                    "end": round(w_end, 4),
                    "section": sec_type,
                    "bar_index": int(bar["bar_index"]),
                    "beats_count": span_bars * 4,
                    "cut_reason": f"BUILD-UP Smooth Lift ({span_bars} Bars / {span_bars*4} Beats)",
                    "energy": round(avg_e, 4),
                    "transition_hint": "Hard Cut (Bar Downbeat)",
                    "group": gi,
                })
                idx += span_bars

            # ── 4. DROP / CLIMAX: Bám nhịp khuông đôi 2 Bars (8 Beats) mượt mà, mở 4 Bars nếu dịu ──
            else:  # sec_type == "drop"
                if (idx % 8 == 0) and remaining_bars >= 6 and float(bar["bass_energy"]) < 0.52:
                    span_bars = 4
                    reason_d = "DROP Smooth Opening Phrase (4 Bars / 16 Beats)"
                elif remaining_bars == 3:
                    span_bars = 3
                    reason_d = "DROP Groove Hold (3 Bars / 12 Beats)"
                elif remaining_bars >= 2:
                    span_bars = 2
                    reason_d = "DROP Steady Groove (2 Bars / 8 Beats)"
                else:
                    span_bars = 1
                    reason_d = "DROP Groove Tail"

                end_bar = sec_bars[idx + span_bars - 1]
                w_end = min(total_dur, float(end_bar["end"]))
                avg_e = sum(x["rms_energy"] for x in sec_bars[idx : idx + span_bars]) / span_bars
                cut_windows.append({
                    "start": round(b_start, 4),
                    "end": round(w_end, 4),
                    "section": sec_type,
                    "bar_index": int(bar["bar_index"]),
                    "beats_count": span_bars * 4,
                    "cut_reason": reason_d,
                    "energy": round(avg_e, 4),
                    "transition_hint": "Hard Cut on 2-Bar Downbeat",
                    "group": gi,
                })
                idx += span_bars

    return _enforce_min_two_bars(cut_windows, total_dur)


# ═════════════════════════════════════════════════════════════════════════════
# 3. THUẬT TOÁN PHÂN BỔ VIDEO CLIP & TÍNH FRAME CHÍNH XÁC (Zero-Gap Frame Math)
# ═════════════════════════════════════════════════════════════════════════════

_NTSC_RATES = {
    23.976: 24000.0 / 1001.0,
    29.97: 30000.0 / 1001.0,
    47.952: 48000.0 / 1001.0,
    59.94: 60000.0 / 1001.0,
    119.88: 120000.0 / 1001.0,
}


def exact_fps(fps: float) -> float:
    """Chuyển 23.976 / 29.97 / 59.94 ... về giá trị chính xác N*1000/1001."""
    f = float(fps)
    for k, v in _NTSC_RATES.items():
        if abs(f - k) < 0.01:
            return v
    return f


def source_frames_for_timeline(tl_frames: int, src_fps: float, tl_fps: float) -> int:
    """
    Số frame nguồn cần truyền vào `AppendToTimeline` để clip chiếm ĐÚNG `tl_frames` trên timeline.
    Đã đo thực tế trên Resolve 21: `endFrame` là exclusive và
        timeline_frames = floor((endFrame - startFrame) * tl_fps / src_fps)
    """
    s, t = exact_fps(src_fps), exact_fps(tl_fps)
    n = max(1, int(math.ceil(tl_frames * s / t - 1e-9)))
    while n > 1 and math.floor(n * t / s + 1e-9) > tl_frames:
        n -= 1
    while math.floor(n * t / s + 1e-9) < tl_frames:
        n += 1
    return n


STYLES = ["chill", "groovy", "relax", "chill_relax", "wave_relax", "classical_relax", "dynamic"]
DEFAULT_STYLE = "chill"
GROUPED_STYLES = ("relax", "chill", "chill_relax", "wave_relax", "classical_relax")   # mặc định bật gom cảnh theo địa danh
RELAX_STYLES = ("relax", "wave_relax", "classical_relax")
CROSS_DISSOLVE_MODES = ("auto", "smart", "all", "none")

# Thời lượng Cross Dissolve mặc định = 1.0 giây (24 frames @ 24fps)
RELAX_DISSOLVE_SEC_BY_SECTION = {
    "intro": 1.00,
    "breakdown": 1.00,
    "outro": 1.00,
    "groove": 1.00,
    "buildup": 1.00,
    "drop": 1.00,
}


def apply_cross_dissolve_to_cuts(
    cuts: List[Dict],
    style: str = DEFAULT_STYLE,
    cross_dissolve: str = "auto",
    dissolve_duration_sec: Optional[float] = None,
    timeline_fps: float = 24.0,
) -> Dict:
    """
    Tính toán và gắn thông số chuyển cảnh Cross Dissolve (`transition_out`) cho danh sách `cuts`.
    Các chế độ `cross_dissolve`:
      - `"auto"`  : Tự động bật Cross Dissolve (mặc định 1.0s) cho nhóm Nhạc Relax (`relax`, `wave_relax`, `classical_relax`),
                    và giữ Hard Cut sắc nét cho nhóm Deep House (`chill`, `groovy`, `chill_relax`, `dynamic`).
      - `"smart"` : Bật Cross Dissolve chọn lọc theo phân đoạn cảm xúc & chuyển chương địa danh cho mọi style.
      - `"all"`   : Chèn Cross Dissolve tại TẤT CẢ các điểm chuyển cảnh liên tiếp trên timeline.
      - `"none"`  : Tắt hoàn toàn Cross Dissolve (100% Hard Cut).
    """
    mode = (cross_dissolve or "auto").strip().lower()
    if mode in ("off", "false", "0", "no"):
        mode = "none"
    elif mode in ("on", "true", "1"):
        mode = "all"
    elif mode not in CROSS_DISSOLVE_MODES:
        mode = "auto"

    fps = float(timeline_fps or 24.0)
    fps_int = int(round(fps))
    us_per_sec = 1_000_000

    def _frames_to_us(f: int) -> int:
        if fps_int > 0 and abs(fps - fps_int) < 1e-3:
            return (int(f) * us_per_sec) // fps_int
        return int((float(f) * us_per_sec) // fps)

    total_boundaries = max(0, len(cuts) - 1)
    dissolve_count = 0
    dur_sec_sum = 0.0

    for idx, c in enumerate(cuts):
        c["transition_out"] = None
        if idx >= len(cuts) - 1:
            continue
        nxt = cuts[idx + 1]
        cur_sec = c.get("section", "groove")
        nxt_sec = nxt.get("section", "groove")
        sec_changed = cur_sec != nxt_sec
        loc_changed = bool(c.get("location") and nxt.get("location") and c.get("location") != nxt.get("location"))

        should_dissolve = False
        base_dur_sec = RELAX_DISSOLVE_SEC_BY_SECTION.get(cur_sec, 1.00)

        if mode == "none":
            should_dissolve = False
        elif mode == "all":
            should_dissolve = True
        elif mode in ("auto", "smart"):
            if mode == "auto" and style not in RELAX_STYLES:
                should_dissolve = False
            elif style in ("relax", "wave_relax"):
                # Chế độ Relax (Sóng âm / Ambient): hòa trộn mượt 1.0s qua các đáy sóng âm (Wave Valleys)
                should_dissolve = True
                base_dur_sec = 1.00
            elif style == "classical_relax":
                if cur_sec in ("intro", "breakdown", "outro") or nxt_sec in ("breakdown", "outro") or sec_changed or loc_changed:
                    should_dissolve = True
                    base_dur_sec = 1.00
            else:
                if cur_sec in ("intro", "breakdown", "outro") or sec_changed or loc_changed:
                    should_dissolve = True
                    base_dur_sec = 1.00

        if not should_dissolve:
            continue

        target_dur_sec = float(dissolve_duration_sec) if (dissolve_duration_sec and dissolve_duration_sec > 0) else base_dur_sec
        dissolve_frames = max(6, int(round(target_dur_sec * fps)))
        # Giới hạn an toàn: thời lượng Cross Dissolve không vượt quá 30% độ dài của cảnh liền trước hoặc liền sau
        min_adj_frames = min(int(c.get("duration_frames", 24)), int(nxt.get("duration_frames", 24)))
        max_allowed_frames = max(6, min(int(round(1.5 * fps)), int(min_adj_frames * 0.30)))
        dissolve_frames = min(dissolve_frames, max_allowed_frames)
        if min_adj_frames < 16:
            # Cảnh quá ngắn (< 0.65s) thì không chèn Cross Dissolve để tránh nháy hình
            continue

        actual_sec = round(dissolve_frames / fps, 4)
        actual_us = _frames_to_us(dissolve_frames)
        c["transition_out"] = {
            "type": "cross_dissolve",
            "name": "Kết hợp",
            "effect_id": "6724845717472416269",
            "duration_frames": int(dissolve_frames),
            "duration_sec": actual_sec,
            "duration_us": int(actual_us),
            "is_overlap": True,
        }
        c["transition_hint"] = f"Cross Dissolve ({dissolve_frames}f / {actual_sec:.2f}s)"
        dissolve_count += 1
        dur_sec_sum += actual_sec

    return {
        "cross_dissolve_mode": mode,
        "cross_dissolve_enabled": dissolve_count > 0,
        "cross_dissolve_count": dissolve_count,
        "total_cut_boundaries": total_boundaries,
        "cross_dissolve_avg_sec": round(dur_sec_sum / dissolve_count, 3) if dissolve_count > 0 else 0.0,
    }


def _location_of(bin_name: str) -> str:
    """Địa danh = Bin con cấp 1 bên dưới Bin source (vd "SOURCE/SPAIN/day1" -> "SPAIN")."""
    parts = [p for p in (bin_name or "").replace("\\", "/").split("/") if p]
    return parts[1] if len(parts) > 1 else (parts[0] if parts else "")


def is_source_a_name(raw_name: str) -> bool:
    """Nhận diện tự động tên Folder/Bin thuộc nhóm 'Source Loại A' (VD: 'A', 'Loai A', 'Loại A', 'Source A', '[A] ...')."""
    if not raw_name:
        return False
    import unicodedata

    nfd = unicodedata.normalize("NFD", str(raw_name).strip().lower().replace("đ", "d"))
    ascii_s = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    for seg in re.split(r"[/\\]+", ascii_s):
        s = seg.strip()
        if not s:
            continue
        if s in ("a", "loai a", "source a", "hang a", "type a", "grade a", "intro a", "folder a", "a source", "[a]", "(a)"):
            return True
        if re.search(r"(?:^|[\s_\-\[\(])(?:loai[\s_\-]*a|source[\s_\-]*a|type[\s_\-]*a|grade[\s_\-]*a|intro[\s_\-]*a|hang[\s_\-]*a)(?:$|[\s_\-\]\)])", s):
            return True
        if re.match(r"^(?:\[a\]|\(a\)|a[\s_\-]+)\w+", s):
            return True
    return False


def is_clip_source_a(clip_dict: Dict, explicit_a_folders: Optional[List[str]] = None) -> bool:
    """Kiểm tra 1 clip có thuộc Folder 'Loại A' (do người dùng đánh dấu hoặc tự nhận diện theo tên) hay không."""
    if clip_dict.get("is_source_a") is True:
        return True
    fpath_norm = str(clip_dict.get("file_path") or "").replace("\\", "/").rstrip("/").lower()
    bin_n = str(clip_dict.get("bin_name") or "").strip()
    rel_f = str(clip_dict.get("relative_folder") or "").strip()
    parent_n = Path(clip_dict.get("file_path") or "").parent.name if clip_dict.get("file_path") else ""

    if explicit_a_folders:
        for raw_a in explicit_a_folders:
            a_str = str(raw_a or "").strip()
            if not a_str:
                continue
            a_low = a_str.lower()
            a_path_norm = a_str.replace("\\", "/").rstrip("/").lower()
            if bin_n.lower() == a_low or rel_f.lower() == a_low or parent_n.lower() == a_low:
                return True
            if fpath_norm and len(a_path_norm) > 2 and ("/" in a_path_norm or ":" in a_path_norm):
                if fpath_norm.startswith(a_path_norm + "/"):
                    return True

    return is_source_a_name(bin_n) or is_source_a_name(rel_f) or is_source_a_name(parent_n)


class ClipPool:
    """
    Kho clip có trạng thái, dùng chung cho nhiều bài nhạc liên tiếp trên cùng timeline.

    Chọn clip:
      - Ưu tiên clip ít được dùng nhất; chọn ngẫu nhiên (có seed) trong nhóm đó -> không lặp theo vòng cố định
      - Không lặp lại clip trong `avoid_repeat` cú cắt gần nhất
      - (tuỳ chọn) Gom theo địa danh: mỗi đoạn nhạc (group) chỉ lấy clip của một Bin địa danh,
        sang đoạn mới mới đổi địa danh (không trùng địa danh của đoạn ngay trước)

    Chọn đoạn hình trong clip (ưu tiên phần GIỮA, bỏ đầu & cuối footage):
      - Bỏ đầu clip  : max(handle_in_sec,  trim_ratio * thời lượng)   (đoạn bấm REC, rung máy, drone cất cánh)
      - Bỏ cuối clip : max(handle_out_sec, trim_ratio * thời lượng)   (đoạn hạ máy, dừng chuyển động)
        (mỗi đầu tối đa 35% clip)
      - Ưu tiên clip có vùng giữa (sau khi bỏ đầu/cuối) đủ dài cho cảnh
      - Cảnh được đặt CĂN GIỮA clip; nếu clip đã dùng, chọn vị trí gần giữa nhất mà không trùng đoạn đã dùng
      - Nếu vùng giữa ngắn hơn cảnh: vẫn căn giữa trên toàn clip (lấn đều vào hai đầu)
    """

    def __init__(
        self,
        catalog: List[Dict],
        handle_in_sec: float = 1.0,
        handle_out_sec: float = 1.0,
        avoid_repeat: int = 4,
        seed: int = 7,
        trim_ratio: float = 0.15,
        group_by_location: bool = False,
        intro_source_a: bool = False,
        source_a_folders: Optional[List[str]] = None,
        preserve_seed: bool = False,
    ) -> None:
        if not catalog:
            raise ValueError("Kho video source trống!")

        base_dir = Path(__file__).resolve().parent
        self.history_path = base_dir.parent / "output_tho_dung" / "last_run_clips.json"
        last_history: Dict = {}
        if not preserve_seed and self.history_path.exists():
            try:
                last_history = json.loads(self.history_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                last_history = {}

        last_seed = last_history.get("seed")
        effective_seed = int(seed)
        if not preserve_seed and last_seed is not None and int(last_seed) == effective_seed:
            effective_seed = (effective_seed * 1664525 + 1013904223) % 9999991
        self.effective_seed = effective_seed
        self.rng = random.Random(effective_seed)

        order = list(range(len(catalog)))
        self.rng.shuffle(order)
        last_first_clips = set((last_history.get("first_clips") or [])[:5])
        if last_first_clips and len(order) > len(last_first_clips):
            for _ in range(8):
                first_names = {catalog[i].get("name", "") for i in order[: min(4, len(order))]}
                if not (first_names & last_first_clips):
                    break
                self.rng.shuffle(order)

        self.last_used_intervals: Dict[str, List[List[float]]] = last_history.get("used_intervals") or {}
        self.items: List[Dict] = []

        # Nạp thông tin nhận diện cú máy động (dynamic camera) từ motion_cache hoặc semantic
        motion_cache: Dict[str, Dict] = {}
        for cand_cache in (
            base_dir.parent / "output_tho_dung" / "motion_cache.json",
            base_dir / "output_tho_dung" / "motion_cache.json",
            base_dir / "output_capcut" / "motion_cache.json",
        ):
            if cand_cache.exists():
                try:
                    loaded = json.loads(cand_cache.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        motion_cache.update(loaded)
                except Exception:
                    pass
        try:
            from motion_zoom import classify_clip_motion_semantic
        except Exception:
            classify_clip_motion_semantic = None

        for rank, idx in enumerate(order):
            c = catalog[idx]
            dur = float(c.get("duration") or c.get("duration_sec") or 0.0)
            head = min(max(handle_in_sec, trim_ratio * dur), dur * 0.25)
            tail = min(max(handle_out_sec, trim_ratio * dur), dur * 0.25)
            fp_key = os.path.normpath(c.get("file_path") or "").lower()
            mc_entry = motion_cache.get(fp_key) or {}
            is_dyn = c.get("is_dynamic_camera")
            if is_dyn is None:
                if fp_key in motion_cache:
                    is_dyn = not bool(mc_entry.get("is_static", False))
                elif classify_clip_motion_semantic is not None:
                    is_static, _ = classify_clip_motion_semantic(c.get("name", ""))
                    is_dyn = not is_static
                else:
                    is_dyn = True
            prev_ivs = self.last_used_intervals.get(fp_key) or self.last_used_intervals.get(c.get("name", "")) or []
            raw_stem = Path(c.get("name") or c.get("file_path") or "").stem.lower()
            canon_stem = re.sub(r"\s*\(\d+\)$", "", raw_stem).strip() or raw_stem

            # Trích xuất đặc trưng thị giác cho Walter Murch's Rule of Six (Luminance, Warmth, Motion Vector)
            sem_luma = 0.52
            sem_warmth = 0.0
            if any(k in raw_stem for k in ("sunset", "sunrise", "golden", "dusk", "dawn", "warm", "orange")):
                sem_warmth = 0.22
                sem_luma = 0.48
            elif any(k in raw_stem for k in ("night", "dark", "evening", "twilight")):
                sem_luma = 0.28
            elif any(k in raw_stem for k in ("sunny", "bright", "beach", "day", "white")):
                sem_luma = 0.64
            if any(k in raw_stem for k in ("ocean", "sea", "blue", "water", "underwater", "turquoise")):
                sem_warmth -= 0.14

            luma_val = float(mc_entry.get("luma_mean", sem_luma))
            contrast_val = float(mc_entry.get("luma_contrast", 0.45))
            warmth_val = float(mc_entry.get("warmth", sem_warmth))
            mvec_val = mc_entry.get("motion_vec") or [0.0, 0.0]
            bg_spd = float(mc_entry.get("bg_speed_pct_s", 1.2 if is_dyn else 0.15))

            is_src_a = is_clip_source_a(c, source_a_folders) if intro_source_a else bool(c.get("is_source_a", False))

            self.items.append({
                **c,
                "is_source_a": bool(is_src_a),
                "duration": dur,
                "frames": int(c.get("frames") or c.get("duration_frames") or round(dur * float(c.get("fps") or 24.0))),
                "pool_index": idx,
                "canon_stem": canon_stem,
                "rank": rank,
                "safe_in_sec": head,
                "safe_out_sec": max(head, dur - tail),
                "usable_dur": max(0.0, dur - head - tail),
                "used": [],
                "prev_run_used": [(float(a), float(b)) for a, b in prev_ivs if len(prev_ivs) > 0],
                "use_count": 0,
                "location": _location_of(c.get("bin_name", "")),
                "is_dynamic_camera": bool(is_dyn),
                "luma_mean": luma_val,
                "luma_contrast": contrast_val,
                "warmth": warmth_val,
                "motion_vec": mvec_val,
                "bg_speed_pct_s": bg_spd,
            })
        # Tăng khoảng cách tránh lặp tối đa theo kích thước kho source để không bao giờ lặp sát nhau
        self.avoid_repeat = max(0, min(max(avoid_repeat, len(self.items) - 1), len(self.items) - 1))
        self.recent: List[int] = []
        self.recent_stems: List[str] = []
        self.last_chosen_clip: Optional[Dict] = None
        self.current_section_type: str = "groove"
        locs = list({p["location"] for p in self.items})
        self.rng.shuffle(locs)
        self.locations = locs
        self.group_by_location = bool(group_by_location) and len(self.locations) > 1
        self.loc_uses = {loc: 0 for loc in self.locations}
        self.group_key = None
        self.group_loc: Optional[str] = None
        self.last_first_location = last_history.get("first_location")
        self.intro_source_a = bool(intro_source_a)
        self.first_pass_cuts: List[Dict] = []
        self.loop_cursor: int = 0

    def has_unused_clips(self) -> bool:
        """Kiểm tra trong kho còn clip nào chưa được dựng lần nào (`use_count == 0`) hay không."""
        return any(p["use_count"] == 0 and float(p["duration"]) >= 0.2 for p in self.items)

    def has_unused_source_a(self) -> bool:
        """Kiểm tra còn clip 'Loại A' nào chưa xuất hiện trên timeline (`use_count == 0`) hay không."""
        return any(p.get("is_source_a") and p["use_count"] == 0 and float(p["duration"]) >= 0.2 for p in self.items)

    def longest_unused_source_a_duration(self, require_dynamic_camera: bool = False) -> float:
        cands = [
            float(p["duration"])
            for p in self.items
            if p.get("is_source_a") and p["use_count"] == 0 and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
        ]
        return max(cands) if cands else 0.0

    def _score_murch_rule_of_six(self, cand: Dict) -> float:
        """
        Chấm điểm chuyển cảnh theo **Walter Murch's Rule of Six** (thang điểm chuẩn hoá 0.0 -> 1.0):
          1. Emotion (51%) & Story/Section Energy (23%): Khớp năng lượng chuyển động & độ sáng của cảnh với phân đoạn nhạc.
          2. Rhythm (10%): Đảm bảo độ dài source dư dả, tránh cắt sát biên.
          3. Eye-Trace & Motion Direction (7%): Ưu tiên hướng lia máy cùng chiều hoặc chuyển động êm, tránh giật ngược hướng 180°.
          4. 2D Plane of Screen & 3D Continuity (9%): Chống Jump-Cut giữa 2 góc máy tĩnh giống hệt nhau và giữ độ chênh sáng/màu hài hoà.
        """
        sec = (self.current_section_type or "groove").lower()
        is_dyn = bool(cand.get("is_dynamic_camera", True))
        bg_spd = float(cand.get("bg_speed_pct_s", 0.8))
        luma_c = float(cand.get("luma_mean", 0.52))
        warm_c = float(cand.get("warmth", 0.0))
        mv_c = cand.get("motion_vec") or [0.0, 0.0]

        # (1 + 2) Emotion & Section Energy Match (trọng số 0.74)
        if sec in ("drop", "buildup"):
            emo_score = 0.92 if is_dyn else 0.68
            if bg_spd >= 0.6:
                emo_score = min(1.0, emo_score + 0.08)
        elif sec in ("intro", "breakdown", "outro"):
            # Đoạn sâu lắng ưu tiên ánh sáng dịu, không quá chói
            luma_harmony = 1.0 - min(0.5, abs(luma_c - 0.50))
            emo_score = 0.85 * luma_harmony + (0.15 if not is_dyn else 0.12)
        else:
            emo_score = 0.88

        prev = self.last_chosen_clip
        if prev is None:
            return round(min(1.0, max(0.1, emo_score)), 4)

        luma_p = float(prev.get("luma_mean", 0.52))
        warm_p = float(prev.get("warmth", 0.0))
        mv_p = prev.get("motion_vec") or [0.0, 0.0]

        # (3) Eye-Trace & Motion Direction Continuity (trọng số 0.07)
        dx1, dy1 = float(mv_p[0]), float(mv_p[1])
        dx2, dy2 = float(mv_c[0]), float(mv_c[1])
        mag1 = math.hypot(dx1, dy1)
        mag2 = math.hypot(dx2, dy2)
        if mag1 > 0.35 and mag2 > 0.35:
            cos_sim = (dx1 * dx2 + dy1 * dy2) / (mag1 * mag2 + 1e-6)
            # Cùng hướng hoặc góc lệch nhẹ -> điểm cao; ngược hướng 180 độ -> trừ điểm nhẹ
            eye_trace_score = 0.5 + 0.5 * cos_sim
        else:
            eye_trace_score = 0.85

        # (4) Luminance & Color Warmth Continuity + Jump-Cut Avoidance (trọng số 0.19)
        luma_diff = abs(luma_c - luma_p)
        warm_diff = abs(warm_c - warm_p)
        # Phạt nếu nhảy sáng đột ngột (> 0.36) hoặc lệch tông màu quá gắt (> 0.45)
        luma_cont = max(0.0, 1.0 - max(0.0, luma_diff - 0.08) * 1.8)
        warm_cont = max(0.0, 1.0 - max(0.0, warm_diff - 0.10) * 1.4)
        plane_score = 0.6 * luma_cont + 0.4 * warm_cont

        # Chống Jump-Cut: 2 cảnh tĩnh liên tiếp cùng địa điểm và có độ sáng/màu gần như trùng khít
        if (
            cand.get("location") == prev.get("location")
            and not is_dyn
            and not bool(prev.get("is_dynamic_camera", True))
            and luma_diff < 0.015
            and warm_diff < 0.015
        ):
            plane_score *= 0.45

        total_score = 0.74 * emo_score + 0.07 * eye_trace_score + 0.19 * plane_score
        return round(min(1.0, max(0.05, total_score)), 4)

    def _select_by_murch_continuity(self, candidates: List[Dict]) -> Dict:
        """Chọn clip từ nhóm ứng viên bằng điểm Murch's Rule of Six kết hợp nhiễu ngẫu nhiên theo Seed."""
        if len(candidates) <= 1 or self.last_chosen_clip is None:
            chosen = self.rng.choice(candidates)
            chosen["_last_murch_score"] = self._score_murch_rule_of_six(chosen)
            return chosen
        scored = []
        for c in candidates:
            base_sc = self._score_murch_rule_of_six(c)
            jitter = self.rng.uniform(-0.045, 0.045)
            scored.append((base_sc + jitter, base_sc, c))
        scored.sort(key=lambda x: x[0], reverse=True)
        top_k = max(1, min(3, (len(scored) + 2) // 3))
        _, real_sc, picked = self.rng.choice(scored[:top_k])
        picked["_last_murch_score"] = real_sc
        return picked

    def save_run_history(self, cuts: List[Dict]) -> None:
        """Lưu lịch sử các clip và khoảng thời gian vừa cắt để lần chạy kế tiếp không lặp lại thứ tự hay vị trí cắt."""
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            used_ivs: Dict[str, List[List[float]]] = {}
            for p in self.items:
                if p["used"]:
                    fp_k = os.path.normpath(p.get("file_path") or "").lower() or p.get("name", "")
                    used_ivs[fp_k] = [[round(a, 3), round(b, 3)] for a, b in p["used"]]
            payload = {
                "seed": self.effective_seed,
                "first_clips": [c.get("clip_name", "") for c in cuts[:8]],
                "first_location": cuts[0].get("location", "") if cuts else "",
                "used_intervals": used_ivs,
            }
            self.history_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def longest_duration(self) -> float:
        return max(float(p["duration"]) for p in self.items)

    def longest_unused_duration(self, require_dynamic_camera: bool = False) -> float:
        """Thời lượng lớn nhất của các clip chưa từng xuất hiện trên timeline (`use_count == 0`)."""
        cands = [
            float(p["duration"])
            for p in self.items
            if p["use_count"] == 0 and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
        ]
        return max(cands) if cands else 0.0

    @staticmethod
    def _free_non_overlapping_intervals(
        p: Dict,
        needed_sec: float,
        min_gap_sec: float = 1.0,
        include_prev_run: bool = False,
    ) -> List[Tuple[float, float]]:
        """
        Tìm tất cả các khoảng thời gian trống `[a, b]` (độ dài `>= needed_sec`) trên source `p`
        hoàn toàn KHÔNG trùng lặp (cách tối thiểu `min_gap_sec`) với các đoạn đã cắt trong `p["used"]`.
        """
        dur = float(p["duration"])
        if dur < needed_sec:
            return []
        edge = min(max(0.35, float(p.get("safe_in_sec", 0.5)) * 0.35), dur * 0.08)
        lo = edge
        hi = max(lo, dur - edge)
        if hi - lo < needed_sec:
            lo, hi = 0.0, dur

        blocked = list(p.get("used") or [])
        if include_prev_run and p.get("prev_run_used"):
            blocked = blocked + list(p["prev_run_used"])
        if not blocked:
            return [(lo, hi)]

        intervals = sorted((max(lo, a - min_gap_sec), min(hi, b + min_gap_sec)) for a, b in blocked)
        free: List[Tuple[float, float]] = []
        cur = lo
        for ba, bb in intervals:
            if ba - cur >= needed_sec:
                free.append((cur, ba))
            cur = max(cur, bb)
        if hi - cur >= needed_sec:
            free.append((cur, hi))
        return free

    # ── Gom theo địa danh ────────────────────────────────────────────────────
    def _select_best_location(self, needed_sec: float = 0.0) -> str:
        prev = self.group_loc
        choices = [loc for loc in self.locations if loc != prev] or list(self.locations)
        if self.group_key is None and self.last_first_location and len(choices) > 1:
            alt = [loc for loc in choices if loc != self.last_first_location]
            if alt:
                choices = alt
        # Ưu tiên tuyệt đối các địa danh còn clip chưa dùng (use_count == 0) và đủ độ dài
        with_unused = [
            loc for loc in choices
            if any(
                p["location"] == loc
                and p["use_count"] == 0
                and float(p["duration"]) >= max(needed_sec + 0.05, 0.1)
                for p in self.items
            )
        ]
        pool_locs = with_unused if with_unused else choices

        def _loc_ratio(loc: str) -> float:
            loc_items = [p for p in self.items if p["location"] == loc]
            total = max(1, len(loc_items))
            used = sum(p["use_count"] for p in loc_items)
            return round(used / float(total), 3)

        min_ratio = min(_loc_ratio(loc) for loc in pool_locs)
        # Mở biên độ để random ngẫu nhiên giữa các địa danh còn nhiều clip chưa dùng
        best_locs = [loc for loc in pool_locs if _loc_ratio(loc) <= min_ratio + 0.25]
        return self.rng.choice(best_locs)

    def set_group(self, key, needed_sec: float = 0.0) -> None:
        """Gọi khi sang đoạn nhạc mới: chọn địa danh còn clip chưa dùng, ngẫu nhiên theo seed."""
        if not self.group_by_location or key == self.group_key:
            return
        self.group_key = key
        self.group_loc = self._select_best_location(needed_sec)
        self.loc_uses[self.group_loc] += 1

    # ── Chọn clip (Chống lặp tuyệt đối & ưu tiên cắt đoạn mới trên source dài) ─
    def _choose(self, items: List[Dict], needed_sec: float, require_dynamic_camera: bool = False) -> Optional[Dict]:
        pool_items = items
        if require_dynamic_camera:
            dyn_items = [p for p in items if p.get("is_dynamic_camera", True)]
            if dyn_items:
                pool_items = dyn_items

        # 1. Ưu tiên tuyệt đối các clip CHƯA DÙNG LẦN NÀO (use_count == 0) và không trùng tên gốc với clip vừa cắt
        last_stem = self.recent_stems[-1] if self.recent_stems else ""
        unused_cands = [
            p for p in pool_items
            if p["use_count"] == 0
            and float(p["duration"]) >= needed_sec + 0.05
            and p.get("canon_stem") != last_stem
        ]
        if not unused_cands and pool_items is not self.items:
            # Nếu folder/địa danh hiện tại đã hết clip mới đủ độ dài, lấy clip chưa dùng từ các folder được chọn khác
            unused_cands = [
                p for p in self.items
                if p["use_count"] == 0
                and float(p["duration"]) >= needed_sec + 0.05
                and p.get("canon_stem") != last_stem
                and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
            ]
        if not unused_cands:
            unused_cands = [
                p for p in self.items
                if p["use_count"] == 0
                and float(p["duration"]) >= needed_sec + 0.05
                and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
            ]
        if unused_cands:
            return self._select_by_murch_continuity(unused_cands)

        # 2. Khi toàn bộ clip đủ độ dài đều đã dùng ít nhất 1 lần:
        #    Ưu tiên các SOURCE DÀI vẫn còn khoảng thời gian trống hoàn toàn KHÔNG TRÙNG LẶP với đoạn đã cắt trước đó!
        fresh = [
            p for p in pool_items
            if p["pool_index"] not in self.recent
            and p.get("canon_stem") != last_stem
            and float(p["duration"]) >= needed_sec + 0.05
        ]
        if not fresh and pool_items is not self.items:
            fresh = [
                p for p in self.items
                if p["pool_index"] not in self.recent
                and p.get("canon_stem") != last_stem
                and float(p["duration"]) >= needed_sec + 0.05
                and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
            ]
        candidates = fresh if fresh else [p for p in self.items if float(p["duration"]) >= needed_sec + 0.05]
        if not candidates:
            return None

        non_overlap_cands = [
            p for p in candidates
            if len(self._free_non_overlapping_intervals(p, needed_sec, min_gap_sec=1.0)) > 0
        ]
        if non_overlap_cands:
            min_u = min(p["use_count"] for p in non_overlap_cands)
            best_non_overlap = [p for p in non_overlap_cands if p["use_count"] == min_u]
            return self._select_by_murch_continuity(best_non_overlap)

        min_use = min(p["use_count"] for p in candidates)
        least_used = [p for p in candidates if p["use_count"] == min_use]
        return self._select_by_murch_continuity(least_used)

    # ── Đặt đoạn hình trong clip (Random vị trí theo seed & tránh trùng đoạn cũ) ─
    def _place(self, p: Dict, needed_sec: float) -> float:
        dur = float(p["duration"])
        if dur <= needed_sec + 0.05:
            return 0.0

        # 1. Thử tìm khoảng thời gian hoàn toàn mới (tránh cả đoạn đã cắt ở lần chạy trước lẫn trong timeline hiện tại)
        if not p["used"] and p.get("prev_run_used"):
            free_prev = self._free_non_overlapping_intervals(p, needed_sec, min_gap_sec=0.6, include_prev_run=True)
            if free_prev:
                fa, fb = self.rng.choice(free_prev)
                return round(self.rng.uniform(fa, max(fa, fb - needed_sec)), 4)

        # 2. Tìm tất cả các khoảng trống không trùng lặp với các đoạn đã dùng trên cùng timeline (`p["used"]`)
        for gap in (1.2, 0.5, 0.1):
            free_ivs = self._free_non_overlapping_intervals(p, needed_sec, min_gap_sec=gap, include_prev_run=False)
            if free_ivs:
                # Nếu đây là lần cắt đầu tiên trên clip (`not p["used"]`), ưu tiên vùng an toàn nhưng random vị trí theo seed
                if not p["used"]:
                    s_lo = min(p["safe_in_sec"], max(0.0, (dur - needed_sec) * 0.35))
                    s_hi = max(s_lo, min(p["safe_out_sec"] - needed_sec, dur - needed_sec))
                    if s_hi > s_lo + 0.2:
                        return round(self.rng.uniform(s_lo, s_hi), 4)
                fa, fb = self.rng.choice(free_ivs)
                return round(self.rng.uniform(fa, max(fa, fb - needed_sec)), 4)

        # 3. Dự phòng: Nếu clip ngắn buộc phải cắt lần nữa, chọn vị trí có độ chồng lấn thấp nhất và xa đoạn cũ nhất
        max_start = max(0.0, dur - needed_sec)
        steps = max(12, int(max_start / 0.15))
        best_candidates: List[Tuple[float, float]] = []
        for i in range(steps + 1):
            x = max_start * i / float(steps)
            overlap = sum(max(0.0, min(x + needed_sec, b) - max(x, a)) for a, b in p["used"])
            min_dist = min((abs((x + needed_sec * 0.5) - ((a + b) * 0.5)) for a, b in p["used"]), default=0.0)
            score = overlap * 20.0 - min_dist
            best_candidates.append((score, x))
        best_candidates.sort(key=lambda item: item[0])
        top_score = best_candidates[0][0]
        top_xs = [x for sc, x in best_candidates if sc <= top_score + 0.25]
        return round(self.rng.choice(top_xs), 4)

    def pick(
        self,
        needed_sec: float,
        require_dynamic_camera: bool = False,
        prefer_source_a: bool = False,
    ) -> Optional[Tuple[Dict, float]]:
        """Chọn clip + điểm In (giây) cho một cú cắt dài `needed_sec`. None nếu không clip nào đủ dài."""
        if prefer_source_a:
            last_stem = self.recent_stems[-1] if self.recent_stems else ""
            a_cands = [
                p for p in self.items
                if p.get("is_source_a")
                and p["use_count"] == 0
                and float(p["duration"]) >= needed_sec - 1e-4
                and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
                and p.get("canon_stem") != last_stem
            ]
            if not a_cands:
                a_cands = [
                    p for p in self.items
                    if p.get("is_source_a")
                    and p["use_count"] == 0
                    and float(p["duration"]) >= needed_sec - 1e-4
                ]
            if a_cands:
                chosen_a = self._select_by_murch_continuity(a_cands)
                actual_span_a = min(needed_sec, float(chosen_a["duration"]))
                src_in_a = self._place(chosen_a, actual_span_a)
                chosen_a["used"].append((src_in_a, src_in_a + actual_span_a))
                chosen_a["use_count"] += 1
                self.last_chosen_clip = chosen_a
                self.recent.append(chosen_a["pool_index"])
                self.recent_stems.append(str(chosen_a.get("canon_stem") or ""))
                while len(self.recent) > self.avoid_repeat:
                    self.recent.pop(0)
                while len(self.recent_stems) > max(2, self.avoid_repeat):
                    self.recent_stems.pop(0)
                return chosen_a, src_in_a

        items = self.items
        if self.group_by_location and self.group_loc is not None:
            local = [p for p in self.items if p["location"] == self.group_loc]
            local_unused = [
                p for p in local
                if p["use_count"] == 0
                and float(p["duration"]) >= needed_sec + 0.05
                and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
            ]
            if local_unused:
                items = local
            else:
                # Nếu địa danh hiện tại đã hết clip chưa dùng (use_count == 0), chuyển ngay sang địa danh khác còn clip mới
                self.group_loc = self._select_best_location(needed_sec)
                local = [p for p in self.items if p["location"] == self.group_loc]
                if any(
                    p["use_count"] == 0
                    and float(p["duration"]) >= needed_sec + 0.05
                    and (not require_dynamic_camera or p.get("is_dynamic_camera", True))
                    for p in local
                ):
                    items = local
                else:
                    items = self.items
        chosen = self._choose(items, needed_sec, require_dynamic_camera=require_dynamic_camera)
        if chosen is None and items is not self.items:
            chosen = self._choose(self.items, needed_sec, require_dynamic_camera=require_dynamic_camera)
        if chosen is None and require_dynamic_camera:
            # Nếu cú cắt bắt buộc là 1 shot duy nhất (vd: 8 bars Buildup của Chill) mà kho không có clip nào dài >= needed_sec,
            # chọn clip dynamic dài nhất hiện có trong kho để giữ nguyên 1 shot duy nhất không bị cắt vụn.
            dyn_pool = [p for p in self.items if p.get("is_dynamic_camera", True)] or self.items
            max_d = max(float(p["duration"]) for p in dyn_pool)
            longest_cands = [p for p in dyn_pool if float(p["duration"]) >= max_d - 0.5]
            min_u = min(p["use_count"] for p in longest_cands)
            best_longest = [p for p in longest_cands if p["use_count"] == min_u]
            chosen = self._select_by_murch_continuity(best_longest)
        if chosen is None:
            return None
        actual_span = min(needed_sec, float(chosen["duration"]))
        src_in = self._place(chosen, actual_span)
        chosen["used"].append((src_in, src_in + actual_span))
        chosen["use_count"] += 1
        self.last_chosen_clip = chosen
        self.recent.append(chosen["pool_index"])
        self.recent_stems.append(str(chosen.get("canon_stem") or ""))
        while len(self.recent) > self.avoid_repeat:
            self.recent.pop(0)
        while len(self.recent_stems) > max(2, self.avoid_repeat):
            self.recent_stems.pop(0)
        return chosen, src_in

    def should_split_for_fresh_clip(
        self,
        needed_sec: float,
        min_shot_sec: float = 3.8,
        require_dynamic_camera: bool = False,
    ) -> bool:
        """
        Kiểm tra nếu cửa sổ cắt dài khiến không còn clip mới (`use_count == 0`) nào đủ dài,
        trong khi kho vẫn còn các clip ngắn hơn (`>= needed_sec/2` và `>= min_shot_sec`) chưa dùng:
        trả về True để chia đôi cửa sổ, giúp sử dụng tối đa các source chưa dùng mà không lặp lại clip cũ.
        """
        if require_dynamic_camera:
            return False
        if needed_sec < min_shot_sec * 2.0:
            return False
        half_sec = needed_sec * 0.5 + 0.05
        long_unused = [p for p in self.items if p["use_count"] == 0 and float(p["duration"]) >= needed_sec + 0.05]
        if long_unused:
            return False
        short_unused = [p for p in self.items if p["use_count"] == 0 and float(p["duration"]) >= half_sec]
        return len(short_unused) > 0


def _split_window(win: Dict) -> List[Dict]:
    """Chia đôi một cú cắt (theo phách) khi không có clip nào đủ dài."""
    mid = round((float(win["start"]) + float(win["end"])) * 0.5, 4)
    beats = win.get("beats_count", 4)
    half = beats / 2 if isinstance(beats, (int, float)) else beats
    a = {**win, "end": mid, "beats_count": half, "cut_reason": win["cut_reason"] + " [split A]"}
    b = {**win, "start": mid, "beats_count": half, "cut_reason": win["cut_reason"] + " [split B]"}
    return [a, b]


def _tag_groups(windows: List[Dict]) -> List[Dict]:
    """Gắn khóa `group` (= chỉ số đoạn nhạc liên tiếp) cho các style chưa có sẵn."""
    gi, prev = -1, None
    for w in windows:
        if "group" not in w:
            if w["section"] != prev:
                gi += 1
            w["group"] = gi
        prev = w["section"]
    return windows


def assign_clips_to_cuts(
    cut_windows: List[Dict],
    pool: ClipPool,
    timeline_fps: float = 24.0,
    record_offset_frames: int = 0,
    segment_frames: Optional[int] = None,
    cut_index_start: int = 1,
    segment_index: int = 0,
    style: str = DEFAULT_STYLE,
    intro_source_a: bool = False,
    intro_source_a_max_sec: float = 120.0,
) -> List[Dict]:
    """
    Ghép từng khoảng cắt `[start, end]` (giây, tương đối đầu bài nhạc) với một source clip.
    Frame trên timeline tính tương đối từ đầu timeline (0-based) = record_offset_frames + round(t * fps).
    Cú cắt cuối được kéo tới đúng `record_offset_frames + segment_frames` (khít với clip nhạc trên A1).
    """
    queue = list(cut_windows)
    planned: List[Dict] = []
    current = int(record_offset_frames)
    seg_end = record_offset_frames + segment_frames if segment_frames else None
    cut_idx = cut_index_start
    min_shot_sec = 8.0 if style in RELAX_STYLES else 4.0

    while queue:
        win = queue.pop(0)
        pool.current_section_type = str(win.get("section", "chill"))
        is_last = not queue
        end_frame = record_offset_frames + int(round(float(win["end"]) * timeline_fps))
        if seg_end is not None:
            end_frame = seg_end if is_last else min(end_frame, seg_end)
        if end_frame <= current:
            continue
        tl_frames = end_frame - current
        needed_sec = tl_frames / float(timeline_fps)
        req_dyn = bool(win.get("require_dynamic_camera", False))

        # ── THUẬT TOÁN LOOP TRÌNH TỰ ĐÃ EDIT KHI FOLDER THIẾU SOURCE ──────────
        # Khi toàn bộ source clips trong folder đã được edit qua 1 lượt (`not pool.has_unused_clips()`)
        # mà thời lượng nhạc vẫn còn: lặp lại (loop) đúng trình tự các video đã edit (`pool.first_pass_cuts`)
        # từ đầu tới cuối cho đến khi lấp đầy 100% thời lượng nhạc (`seg_end`).
        if not pool.has_unused_clips() and pool.first_pass_cuts:
            ref_cut = pool.first_pass_cuts[pool.loop_cursor % len(pool.first_pass_cuts)]
            pool.loop_cursor += 1
            ref_dur_sec = float(ref_cut.get("source_duration_sec") or ref_cut.get("duration_sec") or 5.0)
            ref_max_fit = max(1, int(math.floor(max(0.1, ref_dur_sec - 0.04) * float(timeline_fps))))
            ref_frames = min(max(1, int(ref_cut.get("duration_frames") or tl_frames)), ref_max_fit)

            max_avail_frames = (seg_end - current) if seg_end is not None else tl_frames
            loop_frames = min(ref_frames, max_avail_frames)
            # Nếu phần dư cuối bài nhạc quá ngắn (< 0.4s) và source của ref_cut đủ dài để gộp luôn, kéo khít tới seg_end
            if (
                seg_end is not None
                and 0 < (seg_end - (current + loop_frames)) < max(8, int(round(0.4 * float(timeline_fps))))
                and (seg_end - current) <= ref_max_fit
            ):
                loop_frames = seg_end - current

            loop_end_frame = current + loop_frames
            if loop_end_frame < end_frame:
                rem_start_sec = round((loop_end_frame - record_offset_frames) / float(timeline_fps), 4)
                rem_end_sec = round((end_frame - record_offset_frames) / float(timeline_fps), 4)
                if rem_end_sec > rem_start_sec + 0.02:
                    rem_win = {
                        **win,
                        "start": rem_start_sec,
                        "end": rem_end_sec,
                        "cut_reason": str(win.get("cut_reason") or "") + " [loop-rem]",
                    }
                    queue = [rem_win] + queue

            loop_sec = loop_frames / float(timeline_fps)
            src_fps = float(ref_cut.get("source_fps") or timeline_fps)
            src_total = int(ref_cut.get("source_total_frames") or round(ref_dur_sec * src_fps))
            n_src = source_frames_for_timeline(loop_frames, src_fps, timeline_fps)
            tl_src_start = int(round(float(ref_cut.get("source_in_sec", 0.0)) * float(timeline_fps)))
            max_tl_src_frames = max(loop_frames, int(ref_dur_sec * float(timeline_fps)))
            if tl_src_start + loop_frames > max_tl_src_frames:
                tl_src_start = max(0, max_tl_src_frames - loop_frames)
            tl_src_end = tl_src_start + loop_frames
            src_start = int(round((tl_src_start / float(timeline_fps)) * exact_fps(src_fps)))
            if src_start + n_src > src_total:
                src_start = max(0, src_total - n_src)
            src_end = src_start + n_src

            for p_it in pool.items:
                if p_it.get("file_path") == ref_cut.get("file_path") or p_it.get("name") == ref_cut.get("clip_name"):
                    p_it["use_count"] += 1
                    break

            sec_type = win["section"]
            loop_entry = {
                "cut_index": cut_idx,
                "segment_index": segment_index,
                "section": sec_type,
                "bar_index": win["bar_index"],
                "beats_count": win["beats_count"],
                "cut_reason": str(win.get("cut_reason") or "") + f" [loop #{pool.loop_cursor}]",
                "energy": win["energy"],
                "transition_hint": win["transition_hint"],
                "clip_color": CLIP_RESOLVE_COLORS.get(sec_type, "Blue"),
                "timeline_in_sec": round(current / float(timeline_fps), 6),
                "timeline_out_sec": round(loop_end_frame / float(timeline_fps), 6),
                "duration_sec": round(loop_sec, 6),
                "record_in_frame": int(current),
                "record_out_frame": int(loop_end_frame),
                "duration_frames": int(loop_frames),
                "media_id": ref_cut.get("media_id", ""),
                "clip_name": ref_cut["clip_name"],
                "file_path": ref_cut["file_path"],
                "bin_name": ref_cut.get("bin_name", ""),
                "relative_folder": ref_cut.get("relative_folder", ""),
                "location": ref_cut.get("location", ""),
                "source_fps": src_fps,
                "source_total_frames": src_total,
                "source_duration_sec": round(ref_dur_sec, 4),
                "source_in_sec": round(tl_src_start / float(timeline_fps), 6),
                "source_out_sec": round(tl_src_end / float(timeline_fps), 6),
                "source_start_frame": int(src_start),
                "source_end_frame": int(src_end),
                "source_center_ratio": round(((src_start + src_end) * 0.5 / exact_fps(src_fps)) / ref_dur_sec, 3) if ref_dur_sec else None,
                "source_width": ref_cut.get("source_width"),
                "source_height": ref_cut.get("source_height"),
                "murch_continuity_score": ref_cut.get("murch_continuity_score", 0.9),
                "is_looped_cut": True,
            }
            planned.append(loop_entry)
            cut_idx += 1
            current = loop_end_frame
            continue

        timeline_pos_sec = current / float(timeline_fps)
        use_intro_a_now = bool(
            intro_source_a
            and timeline_pos_sec < float(intro_source_a_max_sec)
            and pool.has_unused_source_a()
        )

        if "group" in win and not use_intro_a_now:
            pool.set_group((segment_index, win["group"]), needed_sec=needed_sec)
        if not use_intro_a_now and pool.should_split_for_fresh_clip(needed_sec, min_shot_sec=min_shot_sec, require_dynamic_camera=req_dyn):
            queue = _split_window(win) + queue
            continue

        # Nếu đang ở 1-2 phút đầu của INTRO SOURCE A, khớp độ dài cửa sổ với clip Loại A chưa dùng để xả mượt không lặp
        if use_intro_a_now:
            max_unused = pool.longest_unused_source_a_duration(require_dynamic_camera=req_dyn)
            if max_unused <= 0.2 and req_dyn:
                max_unused = pool.longest_unused_source_a_duration(require_dynamic_camera=False)
                req_dyn = False
        else:
            # Nếu cửa sổ hiện tại dài hơn mọi clip CHƯA DÙNG (use_count == 0), tự động rút ngắn cửa sổ hiện tại
            max_unused = pool.longest_unused_duration(require_dynamic_camera=req_dyn)
            if max_unused <= 0.2 and req_dyn:
                max_unused = pool.longest_unused_duration(require_dynamic_camera=False)
                req_dyn = False
        if max_unused > 0.2 and max_unused < needed_sec + 0.05:
            fit_sec = max(0.2, round(max_unused - 0.08, 4))
            fit_frames = max(1, int(math.floor(fit_sec * float(timeline_fps))))
            if fit_frames < tl_frames:
                clamped_end = current + fit_frames
                rem_start_t = round((clamped_end - record_offset_frames) / float(timeline_fps), 4)
                rem_end_t = round((end_frame - record_offset_frames) / float(timeline_fps), 4)
                if rem_end_t > rem_start_t + 0.04:
                    rem_win = {
                        **win,
                        "start": rem_start_t,
                        "end": rem_end_t,
                        "cut_reason": str(win.get("cut_reason") or "") + " [unused-rem]",
                    }
                    queue = [rem_win] + queue
                end_frame = clamped_end
                tl_frames = end_frame - current
                needed_sec = tl_frames / float(timeline_fps)

        picked = pool.pick(needed_sec + 0.05, require_dynamic_camera=req_dyn, prefer_source_a=use_intro_a_now)
        if picked is None:
            win_span_sec = float(win["end"]) - float(win["start"])
            max_pool_dur = pool.longest_duration()
            if not req_dyn and (
                win_span_sec >= max(0.8, min_shot_sec * 2.0)
                or win_span_sec > max(2.0, max_pool_dur - 0.08)
            ):
                queue = _split_window(win) + queue
                continue
            # Nếu không thể chia đôi thêm, lấy clip dài nhất hiện có và cắt ngắn cửa sổ khớp độ dài thực của clip
            picked = pool.pick(min(needed_sec, max(0.1, max_pool_dur - 0.1)), require_dynamic_camera=req_dyn)
            if picked is None:
                if win_span_sec > 0.4:
                    queue = _split_window(win) + queue
                    continue
                raise RuntimeError(f"Không có source clip nào dài đủ {needed_sec:.2f}s")
        chosen, src_in_sec = picked

        # Bảo đảm tuyệt đối độ dài cảnh trên Timeline (`tl_frames` / `needed_sec`) KHÔNG BAO GIỜ vượt quá
        # độ dài thực tế của file video nguồn (`chosen["duration"]`), tránh làm hụt cuối clip hoặc lệch Keyframe vào giữa!
        chosen_dur_sec = float(chosen["duration"])
        max_fit_frames = max(1, int(math.floor(max(0.1, chosen_dur_sec - 0.04) * float(timeline_fps))))
        if tl_frames > max_fit_frames:
            clamped_end_frame = current + max_fit_frames
            rem_frames = end_frame - clamped_end_frame
            if rem_frames >= 1:
                rem_start_sec = round((clamped_end_frame - record_offset_frames) / float(timeline_fps), 4)
                rem_end_sec = round((end_frame - record_offset_frames) / float(timeline_fps), 4)
                if rem_end_sec > rem_start_sec + 0.02:
                    rem_win = {
                        **win,
                        "start": rem_start_sec,
                        "end": rem_end_sec,
                        "cut_reason": str(win.get("cut_reason") or "") + " [fit-rem]",
                    }
                    queue = [rem_win] + queue
                end_frame = clamped_end_frame
                tl_frames = end_frame - current
                needed_sec = tl_frames / float(timeline_fps)

        src_fps = float(chosen["fps"] or timeline_fps)
        src_total = int(chosen["frames"])
        n_src = source_frames_for_timeline(tl_frames, src_fps, timeline_fps)
        src_start = int(round(src_in_sec * exact_fps(src_fps)))
        if src_start + n_src > src_total:
            src_start = max(0, src_total - n_src)
        src_end = src_start + n_src  # exclusive

        dur = float(chosen["duration"])
        max_tl_src_frames = max(tl_frames, int(dur * float(timeline_fps)))
        tl_src_start = int(round((src_start / exact_fps(src_fps)) * float(timeline_fps)))
        if tl_src_start + tl_frames > max_tl_src_frames:
            tl_src_start = max(0, max_tl_src_frames - tl_frames)
        tl_src_end = tl_src_start + tl_frames
        src_start = int(round((tl_src_start / float(timeline_fps)) * exact_fps(src_fps)))
        if src_start + n_src > src_total:
            src_start = max(0, src_total - n_src)
        src_end = src_start + n_src  # exclusive
        sec_type = win["section"]
        cut_reason_str = win["cut_reason"]
        if use_intro_a_now and chosen.get("is_source_a"):
            cut_reason_str = f"{cut_reason_str} [IntroA]"
        cut_entry = {
            "cut_index": cut_idx,
            "segment_index": segment_index,
            "section": sec_type,
            "bar_index": win["bar_index"],
            "beats_count": win["beats_count"],
            "cut_reason": cut_reason_str,
            "is_source_a": bool(chosen.get("is_source_a", False)),
            "energy": win["energy"],
            "transition_hint": win["transition_hint"],
            "clip_color": CLIP_RESOLVE_COLORS.get(sec_type, "Blue"),
            # Timeline (frame tương đối đầu timeline, 0-based; out = exclusive)
            "timeline_in_sec": round(current / float(timeline_fps), 6),
            "timeline_out_sec": round(end_frame / float(timeline_fps), 6),
            "duration_sec": round(needed_sec, 6),
            "record_in_frame": int(current),
            "record_out_frame": int(end_frame),
            "duration_frames": int(tl_frames),
            # Source
            "media_id": chosen.get("media_id", ""),
            "clip_name": chosen["name"],
            "file_path": chosen["file_path"],
            "bin_name": chosen.get("bin_name", ""),
            "relative_folder": chosen.get("relative_folder", ""),
            "location": chosen.get("location", ""),
            "source_fps": src_fps,
            "source_total_frames": src_total,
            "source_duration_sec": round(dur, 4),
            "source_in_sec": round(tl_src_start / float(timeline_fps), 6),
            "source_out_sec": round(tl_src_end / float(timeline_fps), 6),
            "source_start_frame": int(src_start),
            "source_end_frame": int(src_end),
            # Tâm cảnh nằm ở bao nhiêu % chiều dài clip (0.5 = chính giữa)
            "source_center_ratio": round(((src_start + src_end) * 0.5 / exact_fps(src_fps)) / dur, 3) if dur else None,
            "source_width": chosen.get("width"),
            "source_height": chosen.get("height"),
            "murch_continuity_score": round(float(chosen.get("_last_murch_score", 0.88)), 4),
        }
        planned.append(cut_entry)
        if len(pool.first_pass_cuts) < len(pool.items):
            pool.first_pass_cuts.append(dict(cut_entry))
        cut_idx += 1
        current = end_frame

    # Dự phòng: nếu sau khi duyệt hết queue mà `current < seg_end`, tiếp tục loop `pool.first_pass_cuts` cho tới đúng `seg_end`
    while seg_end is not None and current < seg_end and (pool.first_pass_cuts or planned):
        seq_source = pool.first_pass_cuts if pool.first_pass_cuts else planned
        ref_cut = seq_source[pool.loop_cursor % len(seq_source)]
        pool.loop_cursor += 1
        ref_dur_sec = float(ref_cut.get("source_duration_sec") or ref_cut.get("duration_sec") or 5.0)
        ref_max_fit = max(1, int(math.floor(max(0.1, ref_dur_sec - 0.04) * float(timeline_fps))))
        ref_frames = min(max(1, int(ref_cut.get("duration_frames") or 48)), ref_max_fit)
        loop_frames = min(ref_frames, seg_end - current)
        loop_end_frame = current + loop_frames
        loop_sec = loop_frames / float(timeline_fps)
        src_fps = float(ref_cut.get("source_fps") or timeline_fps)
        src_total = int(ref_cut.get("source_total_frames") or round(ref_dur_sec * src_fps))
        n_src = source_frames_for_timeline(loop_frames, src_fps, timeline_fps)
        tl_src_start = int(round(float(ref_cut.get("source_in_sec", 0.0)) * float(timeline_fps)))
        max_tl_src_frames = max(loop_frames, int(ref_dur_sec * float(timeline_fps)))
        if tl_src_start + loop_frames > max_tl_src_frames:
            tl_src_start = max(0, max_tl_src_frames - loop_frames)
        tl_src_end = tl_src_start + loop_frames
        src_start = int(round((tl_src_start / float(timeline_fps)) * exact_fps(src_fps)))
        if src_start + n_src > src_total:
            src_start = max(0, src_total - n_src)
        src_end = src_start + n_src
        for p_it in pool.items:
            if p_it.get("file_path") == ref_cut.get("file_path") or p_it.get("name") == ref_cut.get("clip_name"):
                p_it["use_count"] += 1
                break
        planned.append({
            **ref_cut,
            "cut_index": cut_idx,
            "segment_index": segment_index,
            "cut_reason": str(ref_cut.get("cut_reason") or "") + f" [loop #{pool.loop_cursor}]",
            "timeline_in_sec": round(current / float(timeline_fps), 6),
            "timeline_out_sec": round(loop_end_frame / float(timeline_fps), 6),
            "duration_sec": round(loop_sec, 6),
            "record_in_frame": int(current),
            "record_out_frame": int(loop_end_frame),
            "duration_frames": int(loop_frames),
            "source_in_sec": round(tl_src_start / float(timeline_fps), 6),
            "source_out_sec": round(tl_src_end / float(timeline_fps), 6),
            "source_start_frame": int(src_start),
            "source_end_frame": int(src_end),
            "is_looped_cut": True,
        })
        cut_idx += 1
        current = loop_end_frame

    return planned


def build_timeline_markers(
    music_data: Dict,
    timeline_fps: float,
    max_duration: Optional[float] = None,
    record_offset_frames: int = 0,
    label_prefix: str = "",
) -> List[Dict]:
    """Tạo danh sách Timeline Markers cho các phân đoạn nhạc (Sections)."""
    markers: List[Dict] = []
    total_dur = float(music_data["duration"])
    if max_duration is not None:
        total_dur = min(total_dur, float(max_duration))

    for sec in music_data.get("sections", []):
        if float(sec["start"]) >= total_dur:
            continue
        frame_id = record_offset_frames + int(round(float(sec["start"]) * timeline_fps))
        sec_end = min(total_dur, float(sec["end"]))
        dur_frames = max(1, int(round((sec_end - float(sec["start"])) * timeline_fps)))
        sec_type = sec["type"]
        markers.append({
            "frame_id": frame_id,
            "color": SECTION_RESOLVE_COLORS.get(sec_type, "Blue"),
            "name": f"{label_prefix}[{sec_type.upper()}] {sec['label']}",
            "note": (
                f"{music_data.get('audio_name', '')} | Bars {sec['start_bar']}..{sec['end_bar']} "
                f"({sec['num_bars']} bars) | Energy={sec['avg_energy']:.2f} | Bass={sec['avg_bass']:.2f} | "
                f"BPM={music_data['bpm']}"
            ),
            "duration_frames": min(dur_frames, int(timeline_fps * 2)),
            "kind": "section",
        })
    return markers


def _section_stats(cuts: List[Dict]) -> Dict[str, Dict]:
    stats: Dict[str, Dict] = {}
    for c in cuts:
        st = stats.setdefault(c["section"], {"cuts_count": 0, "total_duration_sec": 0.0})
        st["cuts_count"] += 1
        st["total_duration_sec"] = round(st["total_duration_sec"] + c["duration_sec"], 4)
    return stats


# ═════════════════════════════════════════════════════════════════════════════
# 4. MAIN PLANNER ENTRYPOINT & CLI
# ═════════════════════════════════════════════════════════════════════════════

def create_multi_segment_plan(
    segments: List[Dict],
    catalog: List[Dict],
    timeline_fps: float = 24.0,
    style: str = DEFAULT_STYLE,
    handle_in_sec: float = 1.0,
    handle_out_sec: float = 1.0,
    avoid_repeat_window: int = 4,
    seed: int = 7,
    trim_ratio: float = 0.15,
    group_by_location: Optional[bool] = None,
    cross_dissolve: str = "auto",
    dissolve_duration_sec: Optional[float] = None,
    intro_source_a: bool = False,
    source_a_folders: Optional[List[str]] = None,
    intro_source_a_max_sec: float = 120.0,
    preserve_seed: bool = False,
) -> Dict:
    """
    Lập cut-list cho nhiều bài nhạc nối tiếp nhau trên cùng một timeline.

    `segments`: danh sách dict
        {"music_data": <music_analysis>, "record_offset_frames": int (tương đối đầu timeline),
         "duration_frames": int, "label": str (tuỳ chọn)}
    Kho clip (ClipPool) dùng chung -> không lặp cảnh giữa các bài, phân bổ đều cả kho.
    `group_by_location=None` -> tự bật với style `relax` / `chill_relax` / `wave_relax` / `classical_relax`.
    """
    if group_by_location is None:
        group_by_location = style in GROUPED_STYLES
    pool = ClipPool(
        catalog,
        handle_in_sec,
        handle_out_sec,
        avoid_repeat_window,
        seed=seed,
        trim_ratio=trim_ratio,
        group_by_location=group_by_location,
        intro_source_a=intro_source_a,
        source_a_folders=source_a_folders,
        preserve_seed=preserve_seed,
    )
    all_cuts: List[Dict] = []
    all_markers: List[Dict] = []
    seg_summary: List[Dict] = []

    for s_idx, seg in enumerate(segments):
        md = seg["music_data"]
        offset = int(seg.get("record_offset_frames", 0))
        dur_frames = int(seg.get("duration_frames") or round(float(md["duration"]) * timeline_fps))
        max_dur = dur_frames / float(timeline_fps)

        windows = _tag_groups(
            generate_deep_house_cut_windows(
                md,
                style=style,
                max_duration=max_dur,
                max_clip_duration=pool.longest_duration(),
            )
        )
        cuts = assign_clips_to_cuts(
            windows, pool, timeline_fps=timeline_fps,
            record_offset_frames=offset, segment_frames=dur_frames,
            cut_index_start=len(all_cuts) + 1, segment_index=s_idx,
            style=style,
            intro_source_a=intro_source_a,
            intro_source_a_max_sec=intro_source_a_max_sec,
        )
        prefix = f"S{s_idx + 1} " if len(segments) > 1 else ""
        markers = build_timeline_markers(md, timeline_fps, max_duration=max_dur,
                                         record_offset_frames=offset, label_prefix=prefix)
        all_cuts.extend(cuts)
        all_markers.extend(markers)
        seg_summary.append({
            "segment_index": s_idx,
            "label": seg.get("label") or md.get("audio_name", ""),
            "audio_file": md.get("audio_file", ""),
            "audio_name": md.get("audio_name", ""),
            "audio_media_id": seg.get("audio_media_id", ""),
            "start_offset_sec": md.get("start_offset", 0.0),
            "bpm": md["bpm"],
            "record_offset_frames": offset,
            "duration_frames": dur_frames,
            "num_cuts": len(cuts),
            "sections": [f"{x['type']}({x['num_bars']}b)" for x in md.get("sections", [])],
        })

    dissolve_stats = apply_cross_dissolve_to_cuts(
        all_cuts,
        style=style,
        cross_dissolve=cross_dissolve,
        dissolve_duration_sec=dissolve_duration_sec,
        timeline_fps=timeline_fps,
    )
    pool.save_run_history(all_cuts)
    total_frames = max((c["record_out_frame"] for c in all_cuts), default=0)
    murch_scores = [float(c.get("murch_continuity_score", 0.88)) for c in all_cuts]
    murch_avg = round(sum(murch_scores) / len(murch_scores), 4) if murch_scores else 0.90
    return {
        "pipeline": "DaVinci Resolve Deep House Auto Cut & Edit",
        "style": style,
        "timeline_fps": timeline_fps,
        "group_by_location": pool.group_by_location,
        "murch_rule_of_six_avg_score": murch_avg,
        "cross_dissolve": dissolve_stats,
        "trim": {"ratio": trim_ratio, "min_head_sec": handle_in_sec, "min_tail_sec": handle_out_sec},
        "audio_file": seg_summary[0]["audio_file"] if seg_summary else "",
        "audio_name": " + ".join(s["audio_name"] for s in seg_summary),
        "bpm": seg_summary[0]["bpm"] if len(seg_summary) == 1 else [s["bpm"] for s in seg_summary],
        "time_signature": "4/4",
        "total_duration_sec": round(total_frames / float(timeline_fps), 4),
        "total_timeline_frames": total_frames,
        "total_cuts": len(all_cuts),
        "unique_sources_available": len(catalog),
        "unique_sources_used": len({c.get("media_id") or c["clip_name"] for c in all_cuts}),
        "max_clip_reuse": max((p["use_count"] for p in pool.items), default=0),
        "section_statistics": _section_stats(all_cuts),
        "segments": seg_summary,
        "markers": all_markers,
        "cuts": all_cuts,
    }


def create_cut_plan(
    music_analysis_path: str,
    source_dirs: Optional[List[str]] = None,
    media_pool_json: Optional[str] = None,
    timeline_fps: float = 24.0,
    style: str = DEFAULT_STYLE,
    max_duration: Optional[float] = None,
    min_source_duration: float = 2.0,
    handle_in_sec: float = 1.0,
    handle_out_sec: float = 1.0,
    avoid_repeat_window: int = 4,
    seed: int = 7,
    trim_ratio: float = 0.15,
    group_by_location: Optional[bool] = None,
    cross_dissolve: str = "auto",
    dissolve_duration_sec: Optional[float] = None,
) -> Dict:
    """Tạo bản kế hoạch cắt (`cut_list.json`) cho 1 bài nhạc dựng từ đầu timeline."""
    with open(music_analysis_path, "r", encoding="utf-8") as f:
        music_data = json.load(f)

    catalog = load_source_catalog(
        source_dirs=source_dirs,
        media_pool_json=media_pool_json,
        min_duration=min_source_duration,
    )
    dur = float(music_data["duration"])
    if max_duration is not None:
        dur = min(dur, float(max_duration))
    segment = {
        "music_data": music_data,
        "record_offset_frames": 0,
        "duration_frames": int(round(dur * timeline_fps)),
    }
    return create_multi_segment_plan(
        [segment], catalog, timeline_fps=timeline_fps, style=style,
        handle_in_sec=handle_in_sec, handle_out_sec=handle_out_sec,
        avoid_repeat_window=avoid_repeat_window, seed=seed,
        trim_ratio=trim_ratio, group_by_location=group_by_location,
        cross_dissolve=cross_dissolve, dissolve_duration_sec=dissolve_duration_sec,
    )


def print_cut_plan_summary(plan: Dict, preview: int = 25) -> None:
    """In bảng tóm tắt Cut-List ra màn hình console."""
    fps = float(plan["timeline_fps"])
    cd = plan.get("cross_dissolve") or {}
    cd_tag = ""
    if cd.get("cross_dissolve_count", 0) > 0:
        cd_tag = f"  | Cross Dissolve ({cd.get('cross_dissolve_mode')}): {cd.get('cross_dissolve_count')}/{cd.get('total_cut_boundaries')} cuts (~{cd.get('cross_dissolve_avg_sec')}s)"
    print("=" * 96)
    print(f"  KẾ HOẠCH DỰNG (CUT-LIST) — Style: {plan['style'].upper()} @ {fps} FPS"
          f"{'  | gom theo địa danh' if plan.get('group_by_location') else ''}{cd_tag}")
    print("=" * 96)
    for s in plan.get("segments", []):
        start_s = s["record_offset_frames"] / fps
        print(f"  Bài {s['segment_index'] + 1}: {s['audio_name'][:48]:<48} {s['bpm']:>7} BPM | "
              f"từ {start_s:7.2f}s | {s['duration_frames'] / fps:6.2f}s | {s['num_cuts']:>3} cuts")
    print(f"  Thời lượng dựng   : {plan['total_duration_sec']:.2f}s ({plan['total_timeline_frames']} frames)")
    print(f"  Tổng số cú cắt    : {plan['total_cuts']} cuts  |  Clip dùng: "
          f"{plan['unique_sources_used']}/{plan['unique_sources_available']}  |  Lặp tối đa: {plan.get('max_clip_reuse', '-')} lần/clip")
    print("-" * 96)
    for sec, st in plan["section_statistics"].items():
        avg_d = st["total_duration_sec"] / max(1, st["cuts_count"])
        print(f"    - {sec.upper():<10}: {st['cuts_count']:>4} cuts | Tổng: {st['total_duration_sec']:>7.2f}s | TB mỗi cảnh: {avg_d:.2f}s")
    print("-" * 96)
    if preview:
        print(f"  {'#':<5} {'Đoạn':<10} {'Timeline (s)':<18} {'Frames':<14} {'Beats':<6} {'Source Clip':<30} Lý do")
    for c in plan["cuts"][:preview]:
        t_str = f"{c['timeline_in_sec']:>7.2f}-{c['timeline_out_sec']:<7.2f}s"
        f_str = f"{c['record_in_frame']:>5}->{c['record_out_frame']:<5}"
        print(f"  {c['cut_index']:<5} {c['section'].upper():<10} {t_str:<18} {f_str:<14} "
              f"{str(c['beats_count']) + 'b':<6} {c['clip_name'][:28]:<30} {c['cut_reason']}")
    if len(plan["cuts"]) > preview:
        print(f"  ... (Còn {len(plan['cuts']) - preview} cú cắt trong file JSON) ...")
    print("=" * 96)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Lập kế hoạch cắt (Cut-List) theo nhịp Deep House / Relax từ kết quả phân tích nhạc và kho source."
    )
    parser.add_argument("--music", "-m", default="music_analysis.json", help="Đường dẫn tới file music_analysis.json")
    parser.add_argument("--source-dir", "-s", nargs="+", default=None, help="Một hoặc nhiều thư mục chứa kho video source")
    parser.add_argument("--media-pool-json", "-p", default=None, help="File JSON danh sách clips xuất từ DaVinci Resolve Media Pool")
    parser.add_argument("--output", "-o", default="cut_list.json", help="Đường dẫn xuất file cut_list.json")
    parser.add_argument("--fps", type=float, default=24.0, help="Frame rate (FPS) của Timeline (chuẩn: 24)")
    parser.add_argument("--style", choices=STYLES, default=DEFAULT_STYLE,
                        help="chill_relax (MẶC ĐỊNH) | wave_relax | classical_relax | relax | chill | groovy | dynamic")
    parser.add_argument("--cross-dissolve", choices=list(CROSS_DISSOLVE_MODES), default="auto",
                        help="Tùy chọn chèn chuyển cảnh Cross Dissolve ('Kết hợp'): auto (MẶC ĐỊNH: tự bật cho nhạc relax) | smart | all | none")
    parser.add_argument("--dissolve-duration", type=float, default=None,
                        help="Thời lượng Cross Dissolve cố định (giây, VD: 0.8). Mặc định tự động 0.5s-1.0s theo phân đoạn")
    parser.add_argument("--max-duration", "-d", type=float, default=None, help="Giới hạn thời lượng dựng (giây)")
    parser.add_argument("--min-source-duration", type=float, default=2.0, help="Thời lượng tối thiểu của source clip (giây)")
    parser.add_argument("--handle-in", type=float, default=1.0, help="Số giây TỐI THIỂU bỏ ở đầu mỗi source clip")
    parser.add_argument("--handle-out", type=float, default=1.0, help="Số giây TỐI THIỂU bỏ ở cuối mỗi source clip")
    parser.add_argument("--trim-ratio", type=float, default=0.15, help="Tỉ lệ bỏ ở mỗi đầu clip (mặc định 0.15 = 15%%)")
    parser.add_argument("--group-by-location", action=argparse.BooleanOptionalAction, default=None,
                        help="Gom cảnh theo Bin địa danh trong mỗi đoạn nhạc (mặc định: bật với relax / chill_relax)")
    parser.add_argument("--avoid-repeat", type=int, default=4, help="Khoảng cách tối thiểu trước khi dùng lại cùng 1 clip")
    parser.add_argument("--seed", type=int, default=7, help="Seed xáo trộn thứ tự clip (đổi seed để ra bản dựng khác)")
    args = parser.parse_args()

    if not args.source_dir and not args.media_pool_json:
        parser.error("Cần cung cấp ít nhất `--source-dir` hoặc `--media-pool-json`.")

    plan = create_cut_plan(
        music_analysis_path=args.music,
        source_dirs=args.source_dir,
        media_pool_json=args.media_pool_json,
        timeline_fps=args.fps,
        style=args.style,
        max_duration=args.max_duration,
        min_source_duration=args.min_source_duration,
        handle_in_sec=args.handle_in,
        handle_out_sec=args.handle_out,
        avoid_repeat_window=args.avoid_repeat,
        seed=args.seed,
        trim_ratio=args.trim_ratio,
        group_by_location=args.group_by_location,
        cross_dissolve=args.cross_dissolve,
        dissolve_duration_sec=args.dissolve_duration,
    )
    print_cut_plan_summary(plan)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=2, ensure_ascii=False)
    print(f"[OK] Đã lưu bản kế hoạch dựng (Cut-List) tại: {out_path.resolve()}")


if __name__ == "__main__":
    main()
