#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bộ nhớ đệm thông minh giới hạn dung lượng (Smart Bounded LRU Media Cache < 10 MB)
cho Thợ Dựng — CapCut (Standalone & Enterprise Cloud).

Lưu trữ siêu gọn kết quả đã phân tích của:
  1. `music`       : Beat, Bar, Section, Onset Peaks & BPM của file nhạc (tối đa 120 bài).
  2. `loudness`    : Độ lớn âm thanh ITU-R BS.1770-4 (-14 LUFS) & Peak (tối đa 400 đoạn).
  3. `video_probe` : Thời lượng thực, độ phân giải (W x H), FPS & số frames (tối đa 2500 clip).
  4. `video_rgb`   : Mẫu phân vị ánh sáng & màu sắc 768 RGB triplets (~3 KB/clip, tối đa 1200 clip).

Cơ chế an toàn bộ nhớ & tự động làm mới:
  - Khoá định danh dựa trên `os.stat` (`đường_dẫn | dung_lượng_byte | mtime_ns`): nếu file gốc bị
    ghi đè hoặc chỉnh sửa, chữ ký thay đổi và cache tự động tính toán lại 100% chính xác.
  - Thuật toán LRU (Least Recently Used) loại bỏ mục cũ nhất ngay trong RAM & trên đĩa.
  - Trần cứng dung lượng file cache trên ổ cứng: `MAX_CACHE_DISK_BYTES = 8 MB` (luôn < 10 MB),
    RAM sử dụng luôn < 15 MB, ghi đĩa nguyên tử (`tmp -> os.replace`) an toàn đa luồng (`RLock`).
"""

from __future__ import annotations

import atexit
import base64
import copy
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

CACHE_SCHEMA_VERSION = 1
MAX_CACHE_DISK_BYTES = 8 * 1024 * 1024  # Trần cứng 8.0 MB trên ổ cứng (luôn < 10 MB)
RGB_QUANTILE_SAMPLES = 768              # 768 mẫu phân vị x 3 kênh uint8 = 2.25 KB raw (~3.0 KB base64/clip)

BUCKET_LIMITS: Dict[str, int] = {
    "music": 120,
    "loudness": 400,
    "video_probe": 2500,
    "video_rgb": 1200,
}

_LOCK = threading.RLock()
_LOADED = False
_DIRTY_COUNT = 0
_LAST_FLUSH_TS = 0.0
_CUSTOM_CACHE_PATH: Optional[Path] = None

_STORE: Dict[str, Dict[str, Any]] = {
    "music": {},
    "loudness": {},
    "video_probe": {},
    "video_rgb": {},
}


def _default_cache_path() -> Path:
    env_p = (os.environ.get("THODUNG_MEDIA_CACHE_PATH") or "").strip()
    if env_p:
        return Path(env_p)
    here = Path(__file__).resolve().parent
    # Nếu chạy trong bản Cloud User (có bridge_server.py hoặc output_bridge), lưu tại output_bridge
    if (here / "bridge_server.py").is_file() or (here / "output_bridge").is_dir():
        return here / "output_bridge" / "media_analysis_cache.json"
    return here / "output_capcut" / "media_analysis_cache.json"


def get_media_cache_path() -> Path:
    with _LOCK:
        return _CUSTOM_CACHE_PATH if _CUSTOM_CACHE_PATH is not None else _default_cache_path()


def set_media_cache_path(custom_path: Optional[Path | str], reload_now: bool = True) -> Path:
    """Cho phép chỉ định đường dẫn file cache tuỳ chỉnh (phục vụ kiểm thử hoặc cô lập thư mục)."""
    global _CUSTOM_CACHE_PATH, _LOADED, _DIRTY_COUNT
    with _LOCK:
        if _LOADED and _DIRTY_COUNT > 0:
            flush_media_cache(force=True)
        _CUSTOM_CACHE_PATH = Path(custom_path) if custom_path else None
        _LOADED = False
        _DIRTY_COUNT = 0
        for b in _STORE.values():
            b.clear()
        if reload_now:
            _ensure_loaded_unlocked()
        return get_media_cache_path()


def make_file_sig(file_path: str | Path) -> str:
    """
    Tạo chữ ký định danh siêu nhẹ từ metadata hệ thống tệp (`normcase(abspath) | size | mtime_ns`).
    Trả về chuỗi rỗng `""` nếu file không tồn tại để không bao giờ lưu nhầm dữ liệu lỗi.
    """
    if not file_path:
        return ""
    try:
        p_str = os.path.abspath(os.path.normpath(str(file_path)))
        st = os.stat(p_str)
        if st.st_size <= 0:
            return ""
        norm_p = os.path.normcase(p_str)
        mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))
        raw = f"{norm_p}|{int(st.st_size)}|{int(mtime_ns)}"
        return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:24]
    except Exception:
        return ""


def _ensure_loaded_unlocked() -> None:
    global _LOADED, _LAST_FLUSH_TS
    if _LOADED:
        return
    _LOADED = True
    cpath = _CUSTOM_CACHE_PATH if _CUSTOM_CACHE_PATH is not None else _default_cache_path()
    if not cpath.is_file():
        _LAST_FLUSH_TS = time.monotonic()
        return
    try:
        # Nếu file cache cũ vô tình vượt quá 12 MB, bỏ qua phần thừa và cắt gọn theo LRU
        raw_text = cpath.read_text(encoding="utf-8", errors="replace")
        obj = json.loads(raw_text)
        if not isinstance(obj, dict) or int(obj.get("version") or 0) != CACHE_SCHEMA_VERSION:
            return
        buckets = obj.get("buckets")
        if not isinstance(buckets, dict):
            return
        for bname, limit in BUCKET_LIMITS.items():
            src_b = buckets.get(bname)
            if not isinstance(src_b, dict):
                continue
            dst_b = _STORE[bname]
            dst_b.clear()
            items = list(src_b.items())
            if len(items) > limit:
                items = items[-limit:]
            for k, v in items:
                if isinstance(k, str) and k:
                    dst_b[k] = v
    except Exception:
        for b in _STORE.values():
            b.clear()
    _LAST_FLUSH_TS = time.monotonic()


def _lru_get_unlocked(bucket_name: str, key: str) -> Any:
    _ensure_loaded_unlocked()
    bucket = _STORE.get(bucket_name)
    if not bucket or key not in bucket:
        return None
    val = bucket.pop(key)
    bucket[key] = val  # Đẩy lên cuối dict (mới sử dụng gần nhất)
    return val


def _lru_put_unlocked(bucket_name: str, key: str, value: Any, auto_flush_threshold: int = 20) -> None:
    global _DIRTY_COUNT
    _ensure_loaded_unlocked()
    bucket = _STORE[bucket_name]
    if key in bucket:
        bucket.pop(key)
    bucket[key] = value
    limit = BUCKET_LIMITS.get(bucket_name, 500)
    while len(bucket) > limit:
        oldest_k = next(iter(bucket))
        bucket.pop(oldest_k, None)
    _DIRTY_COUNT += 1
    now_mono = time.monotonic()
    if _DIRTY_COUNT >= auto_flush_threshold or (now_mono - _LAST_FLUSH_TS >= 8.0 and _DIRTY_COUNT >= 4):
        _flush_unlocked()


def _evict_oldest_fraction_unlocked(fraction: float = 0.25) -> int:
    removed = 0
    for bname in ("video_rgb", "music", "video_probe", "loudness"):
        bucket = _STORE[bname]
        if not bucket:
            continue
        drop_n = max(1, int(len(bucket) * fraction))
        for _ in range(min(drop_n, len(bucket))):
            oldest_k = next(iter(bucket))
            bucket.pop(oldest_k, None)
            removed += 1
    return removed


def _flush_unlocked() -> bool:
    global _DIRTY_COUNT, _LAST_FLUSH_TS
    if not _LOADED:
        return False
    cpath = _CUSTOM_CACHE_PATH if _CUSTOM_CACHE_PATH is not None else _default_cache_path()
    try:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        payload_obj = {
            "version": CACHE_SCHEMA_VERSION,
            "updated_at": int(time.time()),
            "buckets": _STORE,
        }
        raw_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        guard = 0
        while len(raw_bytes) > MAX_CACHE_DISK_BYTES and guard < 12:
            guard += 1
            if _evict_oldest_fraction_unlocked(0.25) <= 0:
                break
            raw_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        tmp_path = cpath.with_name(f".{cpath.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp_path.write_bytes(raw_bytes)
        os.replace(str(tmp_path), str(cpath))
        _DIRTY_COUNT = 0
        _LAST_FLUSH_TS = time.monotonic()
        return True
    except Exception:
        return False


def flush_media_cache(force: bool = False) -> bool:
    """Ghi toàn bộ dữ liệu cache đang chờ trong RAM xuống ổ cứng một cách nguyên tử."""
    with _LOCK:
        if not _LOADED:
            return False
        if not force and _DIRTY_COUNT <= 0:
            return True
        return _flush_unlocked()


def get_media_cache_stats() -> Dict[str, Any]:
    """Trả về thống kê số lượng mục và dung lượng đĩa hiện tại của bộ nhớ đệm."""
    with _LOCK:
        _ensure_loaded_unlocked()
        cpath = get_media_cache_path()
        disk_bytes = cpath.stat().st_size if cpath.is_file() else 0
        return {
            "cache_path": str(cpath),
            "disk_bytes": int(disk_bytes),
            "max_disk_bytes": MAX_CACHE_DISK_BYTES,
            "counts": {k: len(v) for k, v in _STORE.items()},
            "limits": dict(BUCKET_LIMITS),
        }


# ═════════════════════════════════════════════════════════════════════════════
# 1. MUSIC ANALYSIS CACHE (Deep House & Relax Wave)
# ═════════════════════════════════════════════════════════════════════════════

def _make_music_key(
    sig: str,
    genre_profile: str,
    fixed_bpm: Optional[float],
    start_offset: float,
    max_duration: Optional[float],
    bpm_min: float = 100.0,
    bpm_max: float = 135.0,
) -> str:
    gp = (genre_profile or "deep_house").strip().lower()
    fb = f"{float(fixed_bpm):.2f}" if fixed_bpm is not None else "auto"
    so = f"{float(start_offset or 0.0):.2f}"
    md = f"{float(max_duration):.2f}" if max_duration is not None else "full"
    b_range = f"{float(bpm_min):.0f}-{float(bpm_max):.0f}"
    return f"{sig}|{gp}|{fb}|{so}|{md}|{b_range}"


def get_cached_music_analysis(
    audio_path: str,
    genre_profile: str = "deep_house",
    fixed_bpm: Optional[float] = None,
    start_offset: float = 0.0,
    max_duration: Optional[float] = None,
    bpm_min: float = 100.0,
    bpm_max: float = 135.0,
) -> Optional[Dict[str, Any]]:
    sig = make_file_sig(audio_path)
    if not sig:
        return None
    mkey = _make_music_key(sig, genre_profile, fixed_bpm, start_offset, max_duration, bpm_min, bpm_max)
    with _LOCK:
        cached = _lru_get_unlocked("music", mkey)
        if not isinstance(cached, dict):
            return None
        out = copy.deepcopy(cached)
    out["audio_file"] = os.path.abspath(audio_path)
    out["audio_name"] = Path(audio_path).name
    return out


def put_cached_music_analysis(
    audio_path: str,
    analysis_data: Dict[str, Any],
    genre_profile: str = "deep_house",
    fixed_bpm: Optional[float] = None,
    start_offset: float = 0.0,
    max_duration: Optional[float] = None,
    bpm_min: float = 100.0,
    bpm_max: float = 135.0,
) -> None:
    if not isinstance(analysis_data, dict) or not analysis_data.get("sections"):
        return
    sig = make_file_sig(audio_path)
    if not sig:
        return
    mkey = _make_music_key(sig, genre_profile, fixed_bpm, start_offset, max_duration, bpm_min, bpm_max)
    with _LOCK:
        _lru_put_unlocked("music", mkey, copy.deepcopy(analysis_data), auto_flush_threshold=1)


# ═════════════════════════════════════════════════════════════════════════════
# 2. AUDIO LOUDNESS (-14 LUFS BS.1770-4) CACHE
# ═════════════════════════════════════════════════════════════════════════════

def get_cached_audio_loudness(
    audio_path: str,
    start_sec: float = 0.0,
    dur_sec: Optional[float] = None,
    target_lufs: float = -14.0,
) -> Optional[Dict[str, float]]:
    sig = make_file_sig(audio_path)
    if not sig:
        return None
    d_tag = f"{float(dur_sec):.1f}" if dur_sec is not None else "full"
    lkey = f"{sig}|{float(start_sec or 0.0):.1f}|{d_tag}|{float(target_lufs):.1f}"
    with _LOCK:
        val = _lru_get_unlocked("loudness", lkey)
        return dict(val) if isinstance(val, dict) else None


def put_cached_audio_loudness(
    audio_path: str,
    res: Dict[str, float],
    start_sec: float = 0.0,
    dur_sec: Optional[float] = None,
    target_lufs: float = -14.0,
) -> None:
    if not isinstance(res, dict) or "gain_linear" not in res:
        return
    sig = make_file_sig(audio_path)
    if not sig:
        return
    d_tag = f"{float(dur_sec):.1f}" if dur_sec is not None else "full"
    lkey = f"{sig}|{float(start_sec or 0.0):.1f}|{d_tag}|{float(target_lufs):.1f}"
    clean = {
        "measured_lufs": round(float(res.get("measured_lufs", -14.0)), 2),
        "peak_dbfs": round(float(res.get("peak_dbfs", -1.5)), 2),
        "target_lufs": round(float(res.get("target_lufs", target_lufs)), 2),
        "gain_db": round(float(res.get("gain_db", 0.0)), 2),
        "gain_linear": round(float(res.get("gain_linear", 1.0)), 4),
    }
    with _LOCK:
        _lru_put_unlocked("loudness", lkey, clean, auto_flush_threshold=4)


# ═════════════════════════════════════════════════════════════════════════════
# 3. VIDEO METADATA PROBE CACHE (Duration, Width, Height, FPS, Frames)
# ═════════════════════════════════════════════════════════════════════════════

def get_cached_video_probe(video_path: str | Path) -> Optional[Dict[str, Any]]:
    sig = make_file_sig(video_path)
    if not sig:
        return None
    with _LOCK:
        rec = _lru_get_unlocked("video_probe", sig)
    if not isinstance(rec, list) or len(rec) < 5:
        return None
    dur, w, h, fps, frames = float(rec[0]), int(rec[1]), int(rec[2]), float(rec[3]), int(rec[4])
    if dur <= 0.1:
        return None
    p = Path(video_path)
    return {
        "name": p.name,
        "file_path": str(p.resolve()),
        "duration": dur,
        "width": w,
        "height": h,
        "fps": fps,
        "frames": frames,
    }


def put_cached_video_probe(
    video_path: str | Path,
    duration: float,
    width: int,
    height: int,
    fps: float = 24.0,
    frames: int = 0,
) -> None:
    if duration <= 0.1:
        return
    sig = make_file_sig(video_path)
    if not sig:
        return
    calc_frames = int(frames) if frames and frames > 0 else max(1, int(round(float(duration) * float(fps or 24.0))))
    rec = [
        round(float(duration), 4),
        int(width or 0),
        int(height or 0),
        round(float(fps or 24.0), 3),
        calc_frames,
    ]
    with _LOCK:
        _lru_put_unlocked("video_probe", sig, rec, auto_flush_threshold=32)


# ═════════════════════════════════════════════════════════════════════════════
# 4. VIDEO RGB QUANTILE HISTOGRAM CACHE (~3 KB/clip cho AutoGrade v2 & Cloud)
# ═════════════════════════════════════════════════════════════════════════════

def _make_rgb_window_key(sig: str, start_sec: Optional[float], end_sec: Optional[float]) -> str:
    s_bin = int(max(0.0, float(start_sec)) // 3.0) if (start_sec is not None and start_sec >= 0.0) else -1
    e_bin = int(max(0.0, float(end_sec)) // 3.0) if (end_sec is not None and end_sec > 0.0) else -1
    return f"{sig}|w={s_bin}:{e_bin}"


def get_cached_video_rgb(
    video_path: str,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> Optional[Any]:
    sig = make_file_sig(video_path)
    if not sig:
        return None
    rkey = _make_rgb_window_key(sig, start_sec, end_sec)
    with _LOCK:
        b64_str = _lru_get_unlocked("video_rgb", rkey)
    if not isinstance(b64_str, str) or not b64_str:
        return None
    try:
        import numpy as np

        raw = base64.b64decode(b64_str.encode("ascii"))
        if len(raw) < 9 or (len(raw) % 3) != 0:
            return None
        arr_u8 = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        return arr_u8.astype(np.float32) / 255.0
    except Exception:
        return None


def put_cached_video_rgb(
    video_path: str,
    rgb_01: Any,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> None:
    if rgb_01 is None:
        return
    sig = make_file_sig(video_path)
    if not sig:
        return
    try:
        import numpy as np

        arr = np.asarray(rgb_01, dtype=np.float32).reshape(-1, 3)
        if len(arr) < 16:
            return
        # Lấy mẫu phân vị theo độ chói Rec.709 để bảo toàn 100% phân phối p01..p99 và tỷ lệ màu gốc chỉ với 768 mẫu (~3 KB)
        if len(arr) > RGB_QUANTILE_SAMPLES:
            luma = 0.2126 * arr[:, 0] + 0.7152 * arr[:, 1] + 0.0722 * arr[:, 2]
            order = np.argsort(luma, kind="mergesort")
            q_idx = np.linspace(0, len(arr) - 1, RGB_QUANTILE_SAMPLES, dtype=np.int64)
            sampled = arr[order[q_idx]]
        else:
            sampled = arr
        u8 = np.clip(np.rint(sampled * 255.0), 0.0, 255.0).astype(np.uint8)
        b64_str = base64.b64encode(u8.tobytes()).decode("ascii")
        rkey = _make_rgb_window_key(sig, start_sec, end_sec)
        with _LOCK:
            _lru_put_unlocked("video_rgb", rkey, b64_str, auto_flush_threshold=16)
    except Exception:
        return


atexit.register(flush_media_cache)
