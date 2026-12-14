#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloud_pro_tools.py — Bộ công cụ mở rộng P0 & P1 cho Thợ Dựng CapCut Cloud
=========================================================================
  1. YouTube Chapters (.txt) tự động (hỗ trợ mở rộng mốc thời gian khi Loop tới 12h)
  2. Loop Timeline 12h + Auto-Trim chống cụt nhạc + Disk Smart Guard
  3. Logo Overlay 4 góc tự động đo lường Safe Margin theo độ phân giải & tỷ lệ khung hình
  4. Kho SFX Ambient tự import (lưu cục bộ `sfx_library.json` + quét `assets/sfx/`)
  5. Tự phục hồi Hàng đợi sau mất điện / tắt máy (`queue_recovery.json`, atomic write)
  6. Báo lỗi / Góp ý 1-chạm -> Dev (Google Sheet `Feedback` + hàng đợi offline)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_LOOP_DURATION_SEC = 12 * 3600.0  # 43,200s = 12 tiếng tối đa
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus"}
LOGO_EXTS = {".png", ".webp", ".jpg", ".jpeg", ".bmp"}
VALID_LOGO_CORNERS = ("top_left", "top_right", "bottom_left", "bottom_right")


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


# ---------------------------------------------------------------------------
# 1. LOOP TIMELINE 12H + AUTO-TRIM CHỐNG CỤT NHẠC + DISK SMART GUARD
# ---------------------------------------------------------------------------

def compute_loop_plan(
    base_video_dur: float,
    track_durations: List[float],
    target_sec: float,
    auto_trim: bool = True,
    max_sec: float = MAX_LOOP_DURATION_SEC,
) -> Dict[str, Any]:
    """
    Tính toán kế hoạch lặp toàn bộ Timeline (video + audio) đạt thời lượng mong muốn (tối đa 12h).
    Khi `auto_trim=True`: tự động cắt gọn ở ranh giới kết thúc bài nhạc gần nhất (<= target_sec)
    để video không bao giờ bị cắt cụt giữa chừng bài hát.
    """
    base_v = max(1.0, float(base_video_dur or 0.0))
    tracks = [max(0.5, float(d)) for d in (track_durations or []) if float(d) > 0.1]
    base_a = sum(tracks) if tracks else base_v
    base_unit = min(base_v, base_a) if (tracks and abs(base_v - base_a) > 2.0) else base_a

    capped_12h = float(target_sec) > float(max_sec)
    eff_target = _clamp(float(target_sec), 60.0, float(max_sec))

    if eff_target <= base_unit + 0.5:
        # Target ngắn hơn hoặc bằng timeline gốc
        if auto_trim and tracks and eff_target < base_unit - 0.5:
            acc = 0.0
            cnt = 0
            for d in tracks:
                if acc + d <= eff_target + 0.5:
                    acc += d
                    cnt += 1
                else:
                    break
            if cnt > 0:
                return {
                    "enabled": True,
                    "full_loops": 0,
                    "partial_track_count": cnt,
                    "final_dur": round(acc, 3),
                    "video_loops": 1,
                    "need_tail_fade": False,
                    "capped_12h": capped_12h,
                    "auto_trimmed_sec": round(eff_target - acc, 3),
                }
        return {
            "enabled": True,
            "full_loops": 0,
            "partial_track_count": len(tracks),
            "final_dur": round(eff_target, 3),
            "video_loops": 1,
            "need_tail_fade": eff_target < base_unit - 0.5,
            "capped_12h": capped_12h,
            "auto_trimmed_sec": 0.0,
        }

    full_loops = int(eff_target // base_unit)
    remainder = eff_target - full_loops * base_unit
    partial_cnt = 0
    partial_dur = 0.0
    need_tail_fade = False

    if remainder > 1.0:
        if auto_trim and tracks:
            for d in tracks:
                if partial_dur + d <= remainder + 0.5:
                    partial_dur += d
                    partial_cnt += 1
                else:
                    break
            final_dur = full_loops * base_unit + partial_dur
        else:
            # Không auto-trim: lấy thêm các track đủ phủ phần dư rồi cắt tại eff_target + fade 3s
            if tracks:
                for d in tracks:
                    partial_dur += d
                    partial_cnt += 1
                    if partial_dur >= remainder:
                        break
            final_dur = eff_target
            need_tail_fade = True
    else:
        final_dur = full_loops * base_unit

    final_dur = min(float(max_sec), max(1.0, float(final_dur)))
    video_loops = max(1, int(math.ceil(final_dur / base_v)))
    return {
        "enabled": True,
        "full_loops": full_loops,
        "partial_track_count": partial_cnt,
        "final_dur": round(final_dur, 3),
        "video_loops": video_loops,
        "need_tail_fade": need_tail_fade,
        "capped_12h": capped_12h,
        "auto_trimmed_sec": round(max(0.0, eff_target - final_dur), 3),
    }


def check_disk_space_guard(
    out_dir: Path,
    base_bytes: int,
    base_dur: float,
    final_dur: float,
    reserve_gb: float = 2.0,
) -> Tuple[bool, str]:
    """Kiểm tra dung lượng ổ cứng đích trước khi đóng gói file Loop siêu dài."""
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(str(out_dir))
        ratio = max(1.0, float(final_dur) / max(1.0, float(base_dur)))
        est_bytes = int(float(max(1, base_bytes)) * ratio * 1.08)
        need_bytes = est_bytes + int(reserve_gb * (1024 ** 3))
        free_gb = usage.free / (1024 ** 3)
        est_gb = est_bytes / (1024 ** 3)
        if usage.free < need_bytes:
            return (
                False,
                f"Không đủ dung lượng ổ đĩa đích ({out_dir.drive or out_dir}): "
                f"dự kiến cần ~{est_gb:.1f} GB (+{reserve_gb:.0f} GB dự phòng), "
                f"hiện chỉ còn trống {free_gb:.1f} GB.",
            )
        return True, f"Dung lượng ổ đĩa an toàn (dự kiến ~{est_gb:.1f} GB / còn trống {free_gb:.1f} GB)"
    except Exception as exc:
        return True, f"Bỏ qua kiểm tra dung lượng ổ đĩa: {exc}"


# ---------------------------------------------------------------------------
# 2. YOUTUBE CHAPTERS (.TXT) TỰ ĐỘNG
# ---------------------------------------------------------------------------

def _clean_track_title(raw_name: str, index: int) -> str:
    stem = Path(str(raw_name or "")).stem.strip()
    if not stem:
        return f"Track {index:02d}"
    stem = re.sub(r"^\d{1,3}[\s._\-]+", "", stem).strip()
    stem = re.sub(r"[_]+", " ", stem).strip()
    return stem or f"Track {index:02d}"


def _fmt_ts(sec: float, use_hours: bool) -> str:
    s = max(0, int(round(sec)))
    hh = s // 3600
    mm = (s % 3600) // 60
    ss = s % 60
    if use_hours:
        return f"{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{mm:02d}:{ss:02d}"


def format_youtube_chapters(
    tracks: List[Dict[str, Any]],
    loop_plan: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Xuất danh sách YouTube Chapters chuẩn (`00:00:00 Tên bài hát`).
    Nếu có `loop_plan`, tự động mở rộng toàn bộ mốc thời gian qua mọi vòng lặp.
    """
    if not tracks:
        return ""
    seq: List[Tuple[str, float]] = []
    if loop_plan and loop_plan.get("enabled"):
        full_loops = int(loop_plan.get("full_loops") or 0)
        partial_cnt = int(loop_plan.get("partial_track_count") or 0)
        max_dur = float(loop_plan.get("final_dur") or MAX_LOOP_DURATION_SEC)
        for _ in range(full_loops):
            for idx, tr in enumerate(tracks, 1):
                seq.append((_clean_track_title(tr.get("name", ""), idx), max(0.5, float(tr.get("duration") or 0.0))))
        for idx, tr in enumerate(tracks[:partial_cnt], 1):
            seq.append((_clean_track_title(tr.get("name", ""), idx), max(0.5, float(tr.get("duration") or 0.0))))
        total_dur = min(max_dur, sum(d for _, d in seq))
    else:
        for idx, tr in enumerate(tracks, 1):
            seq.append((_clean_track_title(tr.get("name", ""), idx), max(0.5, float(tr.get("duration") or 0.0))))
        total_dur = sum(d for _, d in seq)

    if not seq:
        return ""
    use_hours = total_dur >= 3600.0
    lines: List[str] = []
    cur = 0.0
    for title, dur in seq:
        if loop_plan and loop_plan.get("enabled") and cur >= float(loop_plan.get("final_dur") or MAX_LOOP_DURATION_SEC) - 0.5:
            break
        lines.append(f"{_fmt_ts(cur, use_hours)} {title}")
        cur += dur
    return "\n".join(lines)


def write_chapters_file(output_mp4: Path, chapters_text: str) -> Optional[Path]:
    if not chapters_text.strip():
        return None
    ch_path = output_mp4.with_name(f"{output_mp4.stem}_chapters.txt")
    ch_path.write_text(chapters_text.strip() + "\n", encoding="utf-8")
    return ch_path


# ---------------------------------------------------------------------------
# 3. LOGO OVERLAY 4 GÓC + TỰ ĐỘNG ĐO LƯỜNG SAFE MARGIN
# ---------------------------------------------------------------------------

def compute_logo_overlay_spec(
    logo_path: str,
    corner: str,
    target_w: int,
    target_h: int,
    scale_pct: float = 0.12,
    opacity: float = 0.90,
) -> Optional[Dict[str, Any]]:
    """
    Tính tọa độ & thông số FFmpeg cho Logo Overlay ở 1 trong 4 góc,
    tự động đo lường Safe Margin theo độ phân giải và tỷ lệ khung hình (16:9 / 9:16).
    """
    lp = str(logo_path or "").strip()
    if not lp or not os.path.isfile(lp):
        return None
    c = str(corner or "top_right").strip().lower()
    if c not in VALID_LOGO_CORNERS:
        c = "top_right"

    w = max(320, int(target_w))
    h = max(320, int(target_h))
    is_vertical = h > w

    # Auto-measured Action/Title Safe Margin (YouTube / Shorts / Broadcast standard)
    mx = max(16, int(round(w * 0.035)))
    my_top = max(16, int(round(h * (0.060 if is_vertical else 0.045))))
    my_bot = max(16, int(round(h * (0.120 if is_vertical else 0.045))))

    eff_scale = _clamp(float(scale_pct), 0.05, 0.28)
    eff_op = _clamp(float(opacity), 0.25, 1.0)
    logo_w = max(48, int(round(w * eff_scale)))

    if c == "top_left":
        ox, oy = f"{mx}", f"{my_top}"
    elif c == "top_right":
        ox, oy = f"W-w-{mx}", f"{my_top}"
    elif c == "bottom_left":
        ox, oy = f"{mx}", f"H-h-{my_bot}"
    else:  # bottom_right
        ox, oy = f"W-w-{mx}", f"H-h-{my_bot}"

    logo_vf = f"scale={logo_w}:-1:flags=lanczos,format=rgba,colorchannelmixer=aa={eff_op:.3f}"
    return {
        "logo_path": lp,
        "corner": c,
        "logo_w": logo_w,
        "margin_x": mx,
        "margin_y": my_top if "top" in c else my_bot,
        "overlay_x": ox,
        "overlay_y": oy,
        "opacity": round(eff_op, 3),
        "logo_vf": logo_vf,
    }


# ---------------------------------------------------------------------------
# 4. KHO SFX AMBIENT TỰ IMPORT
# ---------------------------------------------------------------------------

def _sfx_index_path(work_root: Path) -> Path:
    work_root.mkdir(parents=True, exist_ok=True)
    return work_root / "sfx_library.json"


def load_sfx_library(work_root: Path, app_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    idx_p = _sfx_index_path(work_root)
    items: List[Dict[str, Any]] = []
    seen: set = set()
    if idx_p.is_file():
        try:
            raw = json.loads(idx_p.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for it in raw:
                    fp = str(it.get("path") or "").strip()
                    if fp and os.path.isfile(fp):
                        key = os.path.normpath(fp).lower()
                        if key not in seen:
                            seen.add(key)
                            items.append({
                                "name": str(it.get("name") or Path(fp).stem),
                                "path": os.path.normpath(fp),
                                "source": str(it.get("source") or "imported"),
                            })
        except Exception:
            pass

    if app_dir:
        builtin_dir = app_dir / "assets" / "sfx"
        if builtin_dir.is_dir():
            for fp in sorted(builtin_dir.iterdir()):
                if fp.is_file() and fp.suffix.lower() in AUDIO_EXTS:
                    key = os.path.normpath(str(fp)).lower()
                    if key not in seen:
                        seen.add(key)
                        items.append({
                            "name": fp.stem,
                            "path": os.path.normpath(str(fp)),
                            "source": "builtin",
                        })
    return items


def import_sfx_files(work_root: Path, file_paths: List[str], app_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    cur = load_sfx_library(work_root, app_dir=app_dir)
    seen = {os.path.normpath(it["path"]).lower() for it in cur}
    for fp in file_paths:
        if not fp or not os.path.isfile(fp):
            continue
        p = Path(fp)
        if p.suffix.lower() not in AUDIO_EXTS:
            continue
        key = os.path.normpath(str(p)).lower()
        if key not in seen:
            seen.add(key)
            cur.append({"name": p.stem, "path": os.path.normpath(str(p)), "source": "imported"})
    imported_only = [it for it in cur if it.get("source") != "builtin"]
    _sfx_index_path(work_root).write_text(json.dumps(imported_only, indent=2, ensure_ascii=False), encoding="utf-8")
    return cur


def remove_sfx_file(work_root: Path, target_path: str, app_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    norm_t = os.path.normpath(str(target_path or "")).lower()
    cur = load_sfx_library(work_root, app_dir=app_dir)
    kept = [it for it in cur if os.path.normpath(it["path"]).lower() != norm_t]
    imported_only = [it for it in kept if it.get("source") != "builtin"]
    _sfx_index_path(work_root).write_text(json.dumps(imported_only, indent=2, ensure_ascii=False), encoding="utf-8")
    return kept


# ---------------------------------------------------------------------------
# 5. CRASH / POWER-LOSS RECOVERY (ATOMIC CHECKPOINT)
# ---------------------------------------------------------------------------

def _recovery_path(work_root: Path) -> Path:
    work_root.mkdir(parents=True, exist_ok=True)
    return work_root / "queue_recovery.json"


def save_recovery_state(work_root: Path, queue_type: str, body: Dict[str, Any], statuses: List[str]) -> None:
    rec = {
        "queue_type": queue_type,
        "updated_at": time.time(),
        "body": body,
        "statuses": statuses,
    }
    dst = _recovery_path(work_root)
    tmp = dst.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(dst))


def update_recovery_item(work_root: Path, idx: int, status: str) -> None:
    dst = _recovery_path(work_root)
    if not dst.is_file():
        return
    try:
        rec = json.loads(dst.read_text(encoding="utf-8"))
        st = list(rec.get("statuses") or [])
        if 0 <= idx < len(st):
            st[idx] = status
        rec["statuses"] = st
        rec["updated_at"] = time.time()
        tmp = dst.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(dst))
    except Exception:
        pass


def load_recovery_state(work_root: Path) -> Optional[Dict[str, Any]]:
    dst = _recovery_path(work_root)
    if not dst.is_file():
        return None
    try:
        rec = json.loads(dst.read_text(encoding="utf-8"))
        st = list(rec.get("statuses") or [])
        pending_idxs = [i for i, s in enumerate(st) if s not in ("DONE", "SKIPPED")]
        if not pending_idxs:
            return None
        rec["pending_count"] = len(pending_idxs)
        rec["total_count"] = len(st)
        return rec
    except Exception:
        return None


def clear_recovery_state(work_root: Path) -> None:
    dst = _recovery_path(work_root)
    try:
        if dst.is_file():
            dst.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 6. BÁO LỖI / GÓP Ý 1-CHẠM -> DEV (GOOGLE SHEET + OFFLINE OUTBOX)
# ---------------------------------------------------------------------------

def _get_machine_fingerprint() -> str:
    raw = f"{platform.node()}|{os.environ.get('USERNAME', '')}|{platform.machine()}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:12].upper()


def _resolve_google_sheet_url(app_dir: Path) -> str:
    env_u = str(os.environ.get("THODUNG_SHEET_CLOUD_URL") or "").strip()
    if env_u.startswith("https://script.google.com/"):
        return env_u
    for cand in (
        app_dir.parent / "cloud_config.json",
        app_dir / "cloud_config.json",
        app_dir.parent / ".cloud_runtime_config.json",
        app_dir / ".cloud_runtime_config.json",
    ):
        if cand.is_file():
            try:
                cfg = json.loads(cand.read_text(encoding="utf-8"))
                u = str(cfg.get("google_sheet_cloud_url") or "").strip()
                if u.startswith("https://script.google.com/"):
                    return u
            except Exception:
                pass
    return ""


def submit_feedback_to_sheet(
    work_root: Path,
    app_dir: Path,
    category: str,
    message: str,
    logs: List[str],
    app_version: str = "Cloud v0.2.7",
) -> Dict[str, Any]:
    msg = str(message or "").strip()
    if not msg:
        return {"ok": False, "error": "Vui lòng nhập nội dung góp ý hoặc mô tả lỗi."}

    payload = {
        "action": "submit_feedback",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine_id": _get_machine_fingerprint(),
        "app_version": app_version,
        "category": str(category or "bug").strip(),
        "message": msg[:2000],
        "last_logs": "\n".join(str(x) for x in (logs or [])[-30:])[:4000],
    }

    sheet_url = _resolve_google_sheet_url(app_dir)
    if sheet_url:
        try:
            req = urllib.request.Request(
                sheet_url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                if 200 <= int(getattr(resp, "status", 200)) < 400:
                    return {"ok": True, "delivered": "google_sheet", "message": "Đã gửi phản hồi trực tiếp về đội Dev!"}
        except Exception:
            pass

    # Fallback: lưu hàng đợi offline để không bao giờ mất góp ý
    outbox_p = work_root / "feedback_outbox.json"
    work_root.mkdir(parents=True, exist_ok=True)
    existing: List[Dict[str, Any]] = []
    if outbox_p.is_file():
        try:
            existing = json.loads(outbox_p.read_text(encoding="utf-8"))
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
    existing.append(payload)
    outbox_p.write_text(json.dumps(existing[-50:], indent=2, ensure_ascii=False), encoding="utf-8")
    return {
        "ok": True,
        "delivered": "offline_outbox",
        "message": "Đã lưu phản hồi vào hàng đợi offline (sẽ tự đồng bộ khi có kết nối Google Sheet).",
    }
