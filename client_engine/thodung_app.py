#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
thodung_app.py — THỢ DỰNG: Hệ Thống Auto-Edit CapCut Độc Lập (Standalone App Backend & Launcher)
=================================================================================================
Cung cấp:
  1. Local Server (HTTP JSON API + Real-time Job Stream) kết nối trực tiếp với toàn bộ
     lõi thuật toán Thợ Dựng (`capcut_context`, `analyze_music`, `plan_cuts`, `motion_zoom`, `build_capcut`).
  2. Hỗ trợ song song 2 quy trình làm việc:
     - Luồng Project CapCut (`in_project`): Chỉnh sửa trực tiếp Project đang mở trong CapCut PC,
       hỗ trợ Làm mới Timeline trực tiếp tại Reel 01, tick chọn từng Folder Source, tick chọn từng bài nhạc,
       chạy theo đúng thứ tự Audio trên Timeline hoặc đảo ngẫu nhiên (Random).
     - Luồng File Trong Máy (`local_files`): Chọn trực tiếp nhiều file Audio và nhiều thư mục Video Source 4K
       lưu trong máy để dựng thành Project CapCut mới hoặc ghi vào Project có sẵn.
"""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
if os.name == "nt":
    _ORIG_POPEN_INIT = subprocess.Popen.__init__

    def _silent_popen_init(self: Any, args: Any, *p_args: Any, **p_kwargs: Any) -> None:
        exe_str = ""
        if isinstance(args, (list, tuple)) and args:
            exe_str = str(args[0]).lower()
        elif isinstance(args, str):
            exe_str = args.lower()
        if not any(gui_exe in exe_str for gui_exe in ("msedge.exe", "chrome.exe", "explorer.exe", "capcut.exe")):
            p_kwargs["creationflags"] = int(p_kwargs.get("creationflags", 0) or 0) | NO_WINDOW_FLAG
        _ORIG_POPEN_INIT(self, args, *p_args, **p_kwargs)

    subprocess.Popen.__init__ = _silent_popen_init  # type: ignore[method-assign]

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from analyze_music import analyze_deep_house_track
from build_capcut import (
    COLOR_PRESETS,
    TIMELINE_SPEC,
    build_capcut_from_plan,
    create_new_timeline_in_project,
    ensure_project_timelines_structure,
    import_sources_to_project_bin,
    print_capcut_report,
    set_active_project_timeline,
)
from capcut_context import (
    US_PER_SEC,
    default_capcut_drafts_roots,
    export_capcut_context,
    extract_audio_from_draft,
    extract_audio_from_draft_meta,
    extract_catalog_from_draft_meta,
    list_capcut_drafts,
    list_project_timelines,
    load_draft_json,
    resolve_draft_dir,
)
from plan_cuts import (
    CROSS_DISSOLVE_MODES,
    DEFAULT_STYLE,
    STYLES,
    create_multi_segment_plan,
    load_source_catalog,
    print_cut_plan_summary,
)
from plan_timeline import plan_from_context
from cloud_pro_tools import (
    MAX_LOOP_DURATION_SEC,
    check_disk_space_guard,
    clear_recovery_state,
    compute_logo_overlay_spec,
    compute_loop_plan,
    format_youtube_chapters,
    import_sfx_files,
    load_recovery_state,
    load_sfx_library,
    remove_sfx_file,
    save_recovery_state,
    submit_feedback_to_sheet,
    update_recovery_item,
    write_chapters_file,
)

UI_HTML_PATH = APP_DIR / "ui" / "thodung.html"
ICON_PATH = APP_DIR / "thodung_icon.ico"
WORK_ROOT = APP_DIR / "output_capcut"

try:
    import shutil as _shutil
    _legacy_trial = APP_DIR.parent / "Tho_Dung_CapCut_Trial"
    if _legacy_trial.exists():
        _shutil.rmtree(_legacy_trial, ignore_errors=True)
except Exception:
    pass

JOB_LOCK = threading.Lock()
SUBPROC_LOCK = threading.Lock()
JOB_PAUSED: bool = False
JOB_CANCEL_REQUESTED: bool = False
ACTIVE_JOB_ID: int = 0
ACTIVE_SUBPROC: Optional[subprocess.Popen] = None
ACTIVE_SUBPROCS: set = set()

JOB_STATE: Dict[str, Any] = {
    "running": False,
    "paused": False,
    "phase": "SẴN SÀNG",
    "progress": 0,
    "status_text": "Sẵn sàng.",
    "logs": [],
    "error": None,
    "result": None,
    "started_at": 0.0,
    "elapsed_sec": 0.0,
}

LAST_PING_TIME = time.time()


class JobCancelledError(RuntimeError):
    """Ngoại lệ báo hiệu người dùng đã nhấn nút DỪNG (STOP) tác vụ."""


def _suspend_or_resume_pid(pid: int, suspend: bool) -> bool:
    """Tạm dừng (Suspend) hoặc Tiếp tục (Resume) một tiến trình con trên Windows qua NtSuspendProcess / NtResumeProcess."""
    if os.name != "nt" or not pid:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        ntdll = ctypes.windll.ntdll
        PROCESS_SUSPEND_RESUME = 0x0800
        h_proc = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, int(pid))
        if not h_proc:
            return False
        try:
            if suspend:
                ntdll.NtSuspendProcess(h_proc)
            else:
                ntdll.NtResumeProcess(h_proc)
            return True
        finally:
            kernel32.CloseHandle(h_proc)
    except Exception:
        return False


def _kill_active_subproc() -> None:
    """Chấm dứt ngay lập tức mọi tiến trình con đang chạy (kể cả song song 2 luồng) và giải phóng daemon cũ."""
    global ACTIVE_SUBPROC
    with SUBPROC_LOCK:
        procs_to_kill = list(ACTIVE_SUBPROCS)
        if ACTIVE_SUBPROC is not None and ACTIVE_SUBPROC not in procs_to_kill:
            procs_to_kill.append(ACTIVE_SUBPROC)
        ACTIVE_SUBPROCS.clear()
        ACTIVE_SUBPROC = None
    for proc in procs_to_kill:
        if proc is not None and proc.poll() is None:
            pid = proc.pid
            try:
                _suspend_or_resume_pid(pid, False)
                proc.kill()
            except Exception:
                pass
            if os.name == "nt" and pid:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        capture_output=True,
                        timeout=2,
                        creationflags=NO_WINDOW_FLAG,
                    )
                except Exception:
                    pass
    # Vô hiệu hoá các daemon.pid cũ trong các thư mục Draft CapCut để hot_sync_daemon cũ tự thoát ngay lập tức
    try:
        for root in default_capcut_drafts_roots():
            if not root.exists():
                continue
            for p in root.iterdir():
                if p.name.startswith("."):
                    continue
                try:
                    dpid = p / ".auto_edit_staged" / "daemon.pid"
                    if dpid.exists():
                        dpid.write_text(f"stopped_{int(time.time() * 1000)}", encoding="utf-8")
                except Exception:
                    continue
    except Exception:
        pass


def _check_job_control() -> None:
    """Kiểm tra trạng thái Tạm dừng (PAUSE) hoặc Dừng hẳn (STOP) hoặc bị thay thế bởi Job mới tại mọi điểm mốc."""
    global JOB_PAUSED, JOB_CANCEL_REQUESTED, ACTIVE_JOB_ID
    cur_tid = getattr(threading.current_thread(), "job_id", ACTIVE_JOB_ID)
    if JOB_CANCEL_REQUESTED or cur_tid != ACTIVE_JOB_ID:
        raise JobCancelledError("Đã dừng tác vụ theo yêu cầu người dùng (STOP).")
    while JOB_PAUSED:
        if JOB_CANCEL_REQUESTED or cur_tid != ACTIVE_JOB_ID:
            raise JobCancelledError("Đã dừng tác vụ theo yêu cầu người dùng (STOP).")
        time.sleep(0.15)
    if JOB_CANCEL_REQUESTED or cur_tid != ACTIVE_JOB_ID:
        raise JobCancelledError("Đã dừng tác vụ theo yêu cầu người dùng (STOP).")


def _run_managed_subprocess(cmd: List[str]) -> Tuple[int, str, str]:
    """
    Chạy tiến trình con (như CapCut Render Engine ffmpeg.exe) có hỗ trợ PAUSE (Suspend) và STOP (Kill) tức thì,
    an toàn đa luồng (2-worker parallel NVENC) và hoàn toàn ẩn cửa sổ CMD (`CREATE_NO_WINDOW`).
    """
    global ACTIVE_SUBPROC
    _check_job_control()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        creationflags=NO_WINDOW_FLAG,
    )
    with SUBPROC_LOCK:
        ACTIVE_SUBPROCS.add(proc)
        ACTIVE_SUBPROC = proc
        if JOB_PAUSED and proc.poll() is None:
            _suspend_or_resume_pid(proc.pid, True)
    try:
        out_str, err_str = proc.communicate()
    finally:
        with SUBPROC_LOCK:
            ACTIVE_SUBPROCS.discard(proc)
            if ACTIVE_SUBPROC is proc:
                ACTIVE_SUBPROC = next(iter(ACTIVE_SUBPROCS), None)
    _check_job_control()
    return int(proc.returncode or 0), out_str or "", err_str or ""


class _JobLogStream(io.TextIOBase):
    """Bắt luồng print() thời gian thực từ các module thuật toán để truyền lên giao diện Thợ Dựng."""

    def __init__(self, orig_stream: Any) -> None:
        self.orig = orig_stream
        self.buf = ""

    def write(self, s: str) -> int:
        if self.orig:
            try:
                self.orig.write(s)
                self.orig.flush()
            except Exception:
                pass
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            clean = line.rstrip("\r")
            if clean.strip():
                self._push_line(clean)
        return len(s)

    def flush(self) -> None:
        if self.orig:
            try:
                self.orig.flush()
            except Exception:
                pass

    @staticmethod
    def _push_line(line: str) -> None:
        raw = line.strip()
        if not raw:
            return
        # Tối giản thông tin hiển thị trên bảng thông báo HUD: loại bỏ viền ASCII, bảng phân cảnh dài và chi tiết thừa
        if raw.startswith("====") or raw.startswith("----") or raw.startswith("# |") or raw.startswith("0"):
            return
        if any(
            skip_tok in raw
            for skip_tok in (
                "Tên Draft CapCut",
                "Thư mục Draft",
                "Chuẩn khung hình",
                "Mismatched res.",
                "Cây thư mục Bin",
                "Kiểm tra liên tục",
                "Markers phân đoạn",
                "[Hot-Sync Active]",
                "rồi mở lại project",
                "[Folder Filter]",
                "[Audio Order]",
                "CẢNH CẮT ĐẦU TIÊN",
                "THỢ DỰNG — BẮT ĐẦU",
            )
        ):
            return

        concise: Optional[str] = None
        cur_tid = getattr(threading.current_thread(), "job_id", ACTIVE_JOB_ID)
        with JOB_LOCK:
            if JOB_CANCEL_REQUESTED or not JOB_STATE.get("running") or cur_tid != ACTIVE_JOB_ID:
                return
            if "[1/3]" in raw or "Đọc CapCut Project" in raw or "Quét kho" in raw:
                JOB_STATE["phase"] = "ĐANG ĐỌC PROJECT..."
                JOB_STATE["progress"] = max(JOB_STATE["progress"], 15)
                concise = "[1/3] Đang đọc Project & đồng bộ Media Bin..."
                JOB_STATE["status_text"] = concise
            elif "[2/3]" in raw or "Phân tích" in raw:
                JOB_STATE["phase"] = "ĐANG PHÂN TÍCH NHỊP..."
                JOB_STATE["progress"] = max(JOB_STATE["progress"], 42)
                concise = "[2/3] Đang phân tích nhịp nhạc & lập phân cảnh..."
                JOB_STATE["status_text"] = concise
            elif "Tổng số điểm cắt" in raw:
                JOB_STATE["phase"] = "ĐÃ LẬP BẢNG PHÂN CẢNH"
                JOB_STATE["progress"] = max(JOB_STATE["progress"], 65)
                concise = f"[PHÂN CẢNH] {raw}"
                JOB_STATE["status_text"] = concise
            elif "[3/3]" in raw or "Ghi Timeline" in raw:
                JOB_STATE["phase"] = "ĐANG GHI TIMELINE..."
                JOB_STATE["progress"] = max(JOB_STATE["progress"], 78)
                concise = "[3/3] Đang lưu Media Bin chung & ghi Timeline 4K..."
                JOB_STATE["status_text"] = concise
            elif "-> Đã đo" in raw:
                JOB_STATE["progress"] = max(JOB_STATE["progress"], 88)
                JOB_STATE["status_text"] = raw
            elif "Đang cân bằng sáng & màu AutoGrade" in raw:
                JOB_STATE["progress"] = max(JOB_STATE["progress"], 93)
                JOB_STATE["status_text"] = raw
            elif "Auto-Reload OK" in raw or "ĐÃ DỰNG XONG" in raw:
                JOB_STATE["progress"] = 98
                concise = "[HOÀN TẤT] Đã ghi Timeline & đồng bộ Folder chung Project."
                JOB_STATE["status_text"] = concise
            elif any(
                k in raw
                for k in (
                    "[KHAY EDIT",
                    "[KHAY RENDER",
                    "[AUTO-RELOAD",
                    "[XUẤT MP4",
                    "[MÃ BIÊN TẬP]",
                    "[CẢNH BÁO]",
                    "[LỖI",
                    "[ĐÃ DỪNG",
                    "[TẠM DỪNG]",
                    "[TIẾP TỤC]",
                    "[DỪNG TÁC VỤ]",
                )
            ):
                concise = raw.replace(">>> ", "")

            if concise:
                if not JOB_STATE["logs"] or JOB_STATE["logs"][-1] != concise:
                    JOB_STATE["logs"].append(concise)
                if len(JOB_STATE["logs"]) > 15:
                    JOB_STATE["logs"] = JOB_STATE["logs"][-15:]


def flush_capcut_live_timeline(target_dir: Path) -> bool:
    """
    Đồng bộ cấu trúc `Timelines/project.json` và `timeline_layout.json` trực tiếp trên đĩa
    (KHÔNG dùng click chuột tự động để tránh làm tách khung hình Timeline trong CapCut).
    """
    if not target_dir or not target_dir.exists():
        return False
    try:
        is_locked = (target_dir / ".locked").exists()
        ensure_project_timelines_structure(target_dir, write_disk=not is_locked)
        return True
    except Exception:
        return False


def inspect_single_draft(
    draft_dir: Path,
    include_cuts: bool = True,
    timeline_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Đọc thông tin chi tiết của 1 Project CapCut (cả danh sách Timelines, Timeline đang chọn và Media Bin)."""
    is_locked = (draft_dir / ".locked").exists()
    try:
        ensure_project_timelines_structure(draft_dir, write_disk=not is_locked)
    except Exception:
        pass
    if include_cuts:
        # Tự động gom mọi source video & audio trên tất cả các Timeline về Folder chung của Project
        try:
            import_sources_to_project_bin(draft_dir)
        except Exception:
            pass
    timelines = list_project_timelines(draft_dir)
    active_tl_id = timeline_id
    active_tl_name = "Timeline 01"
    if timelines:
        if active_tl_id:
            matched = next(
                (t for t in timelines if t["id"] == active_tl_id or t["name"].lower() == active_tl_id.lower()),
                None,
            )
            if matched:
                active_tl_id = matched["id"]
                active_tl_name = matched["name"]
            else:
                main_t = next((t for t in timelines if t.get("is_main")), timelines[0])
                active_tl_id = main_t["id"]
                active_tl_name = main_t["name"]
        else:
            main_t = next((t for t in timelines if t.get("is_main")), timelines[0])
            active_tl_id = main_t["id"]
            active_tl_name = main_t["name"]

    info: Dict[str, Any] = {
        "name": draft_dir.name,
        "draft_dir": str(draft_dir),
        "is_open_in_capcut": (draft_dir / ".locked").exists(),
        "timelines": timelines,
        "active_timeline_id": active_tl_id or "default",
        "active_timeline_name": active_tl_name,
        "audio_files": [],
        "has_timeline_audio": False,
        "timeline_audio_count": 0,
        "video_count": 0,
        "folder_counts": {},
        "existing_cuts_count": 0,
        "existing_transitions_count": 0,
        "existing_zoom_count": 0,
        "timeline_cuts": [],
        "duration_sec": 0.0,
        "fps": 24.0,
        "resolution": "3840x2160",
    }
    try:
        draft = load_draft_json(draft_dir, timeline_id=active_tl_id)
        fps = float(draft.get("fps") or 24.0)
        canvas = draft.get("canvas_config") or {}
        info["fps"] = fps
        info["resolution"] = f"{canvas.get('width', 3840)}x{canvas.get('height', 2160)}"
        info["duration_sec"] = round(float(draft.get("duration") or 0) / US_PER_SEC, 2)

        materials = draft.get("materials") or {}
        v_mats = {m["id"]: m for m in materials.get("videos", []) if isinstance(m, dict) and "id" in m}
        tr_mats = {m["id"]: m for m in materials.get("transitions", []) if isinstance(m, dict) and "id" in m}

        v_tracks = [t for t in draft.get("tracks", []) if t.get("type") == "video"]
        timeline_cuts: List[Dict[str, Any]] = []
        zoom_cnt = 0
        if v_tracks:
            segs = v_tracks[0].get("segments", [])
            info["existing_cuts_count"] = len(segs)
            if include_cuts:
                for idx_s, seg in enumerate(segs):
                    vmat = v_mats.get(seg.get("material_id", ""), {})
                    fpath = vmat.get("path") or vmat.get("file_path") or ""
                    cname = vmat.get("material_name") or (Path(fpath).name if fpath else f"Cut {idx_s + 1}")
                    folder_n = Path(fpath).parent.name if fpath else "Root"
                    dur_s = round(float((seg.get("target_timerange") or {}).get("duration", 0)) / US_PER_SEC, 2)
                    tr_out = None
                    for ref_id in seg.get("extra_material_refs", []):
                        if ref_id in tr_mats:
                            tdur_s = round(float(tr_mats[ref_id].get("duration", 800000)) / US_PER_SEC, 2)
                            tr_out = {"type": "cross_dissolve", "duration_sec": tdur_s}
                            break
                    kfs = seg.get("common_keyframes") or []
                    az = None
                    if kfs:
                        zoom_cnt += 1
                        az = {"applied": True, "direction": "in"}
                    timeline_cuts.append({
                        "cut_index": idx_s + 1,
                        "section": "TIMELINE",
                        "clip_name": cname,
                        "relative_folder": folder_n,
                        "duration_sec": dur_s,
                        "transition_out": tr_out,
                        "auto_zoom": az,
                    })

        info["timeline_cuts"] = timeline_cuts
        info["existing_zoom_count"] = zoom_cnt
        info["existing_transitions_count"] = len(materials.get("transitions", []))

        try:
            tl_audios: List[Dict] = []
            try:
                tl_audios = extract_audio_from_draft(draft, timeline_fps=fps, draft_dir=None)
            except Exception:
                tl_audios = []

            bin_audios: List[Dict] = []
            try:
                bin_audios = extract_audio_from_draft_meta(draft_dir, timeline_fps=fps)
            except Exception:
                bin_audios = []

            if not tl_audios and not bin_audios:
                for tl_item in timelines:
                    c_path = tl_item.get("content_path")
                    if not c_path or not Path(c_path).exists():
                        continue
                    try:
                        other_d = json.loads(Path(c_path).read_text(encoding="utf-8", errors="replace"))
                        other_a = extract_audio_from_draft(other_d, timeline_fps=fps, draft_dir=None)
                        if other_a:
                            bin_audios = other_a
                            break
                    except Exception:
                        continue

            combined_audios: List[Dict] = []
            seen_tl_paths = set()
            for idx, a in enumerate(tl_audios):
                fp_low = (a.get("file_path") or "").lower()
                if fp_low:
                    seen_tl_paths.add(fp_low)
                combined_audios.append({
                    "name": a["name"],
                    "file_path": a["file_path"],
                    "duration_sec": a["duration_sec"],
                    "in_timeline": True,
                    "timeline_order": idx + 1,
                })
            for a in bin_audios:
                fp_low = (a.get("file_path") or "").lower()
                if fp_low and fp_low in seen_tl_paths:
                    continue
                if fp_low:
                    seen_tl_paths.add(fp_low)
                combined_audios.append({
                    "name": a["name"],
                    "file_path": a["file_path"],
                    "duration_sec": a["duration_sec"],
                    "in_timeline": False,
                    "timeline_order": None,
                })

            info["audio_files"] = combined_audios
            info["has_timeline_audio"] = len(tl_audios) > 0
            info["timeline_audio_count"] = len(tl_audios)
            if info["duration_sec"] <= 0 and combined_audios:
                info["duration_sec"] = round(sum(float(a["duration_sec"]) for a in combined_audios), 2)
        except Exception:
            pass
    except Exception:
        pass

    try:
        cat = extract_catalog_from_draft_meta(draft_dir, min_duration=0.2, default_fps=info["fps"])
        info["video_count"] = len(cat)
        fcounts: Dict[str, int] = {}
        for c in cat:
            bname = c.get("bin_name") or c.get("relative_folder") or "Root"
            fcounts[bname] = fcounts.get(bname, 0) + 1
        info["folder_counts"] = fcounts
    except Exception:
        pass

    return info


def get_all_drafts_summary() -> List[Dict[str, Any]]:
    raw_drafts = list_capcut_drafts()
    out: List[Dict[str, Any]] = []
    for d in raw_drafts[:35]:
        p = Path(d["draft_dir"])
        if not p.exists():
            continue
        out.append(inspect_single_draft(p, include_cuts=False))
    out.sort(key=lambda x: (not x["is_open_in_capcut"]))
    return out


def native_browse_folder(title: str = "Chọn thư mục chứa Video Source 4K") -> Optional[str]:
    ps_script = f"""
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = '{title}'
    $dlg.ValidateNames = $false
    $dlg.CheckFileExists = $false
    $dlg.CheckPathExists = $true
    $dlg.FileName = 'Chọn Thư Mục Này'
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {{
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        Write-Output ([System.IO.Path]::GetDirectoryName($dlg.FileName))
    }}
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        path = (res.stdout or "").strip()
        return path if path and os.path.isdir(path) else None
    except Exception:
        return None


def native_browse_audio_files() -> List[str]:
    ps_script = """
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = 'Chọn 1 hoặc nhiều bài nhạc'
    $dlg.Filter = 'Audio Files (*.mp3;*.wav;*.flac;*.m4a;*.aac;*.ogg)|*.mp3;*.wav;*.flac;*.m4a;*.aac;*.ogg|All Files (*.*)|*.*'
    $dlg.Multiselect = $true
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        foreach ($f in $dlg.FileNames) {
            Write-Output $f
        }
    }
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        return [ln for ln in lines if os.path.isfile(ln)]
    except Exception:
        return []


def native_browse_video_file(title: str = "Chọn Video Intro của Channel (.mp4, .mov, .mkv...)") -> Optional[str]:
    ps_script = f"""
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = '{title.replace("'", "''")}'
    $dlg.Filter = 'Video Files (*.mp4;*.mov;*.mkv;*.m4v;*.webm;*.avi)|*.mp4;*.mov;*.mkv;*.m4v;*.webm;*.avi|All Files (*.*)|*.*'
    $dlg.Multiselect = $false
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {{
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        Write-Output $dlg.FileName
    }}
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        p = (res.stdout or "").strip()
        return p if p and os.path.isfile(p) else None
    except Exception:
        return None


def _sanitize_render_filename_stem(raw_name: str, fallback_stem: str = "Video_Render") -> str:
    import re

    s = str(raw_name or "").strip()
    if s.lower().endswith(".mp4"):
        s = s[:-4].strip()
    # Loại bỏ ký tự cấm trên Windows nhưng giữ nguyên dấu tiếng Việt, khoảng trắng, ngoặc và gạch ngang
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", s).strip(" ._")
    return cleaned if cleaned else fallback_stem


def _resolve_unique_mp4_path(
    out_dir: Path,
    custom_filename: str,
    fallback_stem: str,
    item_index: int = 0,
    total_items: int = 1,
    shared_batch_name: str = "",
) -> Path:
    per_item = str(custom_filename or "").strip()
    shared = str(shared_batch_name or "").strip()
    if per_item:
        stem = _sanitize_render_filename_stem(per_item, fallback_stem)
    elif shared:
        base_stem = _sanitize_render_filename_stem(shared, fallback_stem)
        stem = f"{base_stem}_{item_index + 1:02d}" if total_items > 1 else base_stem
    else:
        stem = _sanitize_render_filename_stem(fallback_stem, "Video_Render")

    cand = out_dir / f"{stem}.mp4"
    if not cand.exists():
        return cand
    for suffix_i in range(2, 1000):
        cand_i = out_dir / f"{stem} ({suffix_i}).mp4"
        if not cand_i.exists():
            return cand_i
    return out_dir / f"{stem}_{int(time.time()) % 10000}.mp4"


def native_browse_lut_file() -> Optional[str]:
    ps_script = """
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = 'Chọn file LUT màu (.cube hoặc .3dl)'
    $dlg.Filter = 'LUT Files (*.cube;*.3dl)|*.cube;*.3dl|All Files (*.*)|*.*'
    $dlg.Multiselect = $false
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        Write-Output $dlg.FileName
    }
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        p = (res.stdout or "").strip()
        return p if p and os.path.isfile(p) else None
    except Exception:
        return None


def native_browse_shotlist_file() -> Optional[str]:
    ps_script = """
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = 'Chọn file Kịch bản / Shotlist (.md, .json, .txt)'
    $dlg.Filter = 'Shotlist / Kịch bản (*.md;*.json;*.txt)|*.md;*.json;*.txt|All Files (*.*)|*.*'
    $dlg.Multiselect = $false
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        Write-Output $dlg.FileName
    }
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        p = (res.stdout or "").strip()
        return p if p and os.path.isfile(p) else None
    except Exception:
        return None


def native_browse_logo_file() -> Optional[str]:
    ps_script = """
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = 'Chọn file Logo kênh (.png, .webp, .jpg)'
    $dlg.Filter = 'Logo Images (*.png;*.webp;*.jpg;*.jpeg)|*.png;*.webp;*.jpg;*.jpeg|All Files (*.*)|*.*'
    $dlg.Multiselect = $false
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        Write-Output $dlg.FileName
    }
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        p = (res.stdout or "").strip()
        return p if p and os.path.isfile(p) else None
    except Exception:
        return None


def native_browse_sfx_files() -> List[str]:
    ps_script = """
    Add-Type -AssemblyName System.Windows.Forms
    $dummy = New-Object System.Windows.Forms.Form
    $dummy.TopMost = $true
    $dummy.StartPosition = 'CenterScreen'
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = 'Chọn 1 hoặc nhiều file SFX Ambient (.mp3, .wav, .flac, .m4a)'
    $dlg.Filter = 'Audio SFX (*.mp3;*.wav;*.flac;*.m4a;*.aac;*.ogg)|*.mp3;*.wav;*.flac;*.m4a;*.aac;*.ogg|All Files (*.*)|*.*'
    $dlg.Multiselect = $true
    if ($dlg.ShowDialog($dummy) -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        foreach ($fn in $dlg.FileNames) { Write-Output $fn }
    }
    """
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        return [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip() and os.path.isfile(ln.strip())]
    except Exception:
        return []


def scan_local_sources(source_dirs: List[str], audio_files: List[str], include_catalog: bool = False) -> Dict[str, Any]:
    valid_dirs = [d for d in source_dirs if d and os.path.isdir(d)]
    catalog: List[Dict] = []
    if valid_dirs:
        try:
            catalog = load_source_catalog(source_dirs=valid_dirs, min_duration=1.0)
        except Exception:
            catalog = []

    folder_counts: Dict[str, int] = {}
    for c in catalog:
        b = c.get("bin_name") or c.get("relative_folder") or Path(c["file_path"]).parent.name
        folder_counts[b] = folder_counts.get(b, 0) + 1

    audio_info: List[Dict] = []
    for af in audio_files:
        if not af or not os.path.isfile(af):
            continue
        dur_sec = 0.0
        try:
            import av
            cont = av.open(af)
            if cont.duration:
                dur_sec = round(float(cont.duration) / 1_000_000.0, 2)
            cont.close()
        except Exception:
            pass
        audio_info.append({
            "name": Path(af).name,
            "file_path": af,
            "duration_sec": dur_sec,
        })

    res = {
        "video_count": len(catalog),
        "folder_counts": folder_counts,
        "audio_files": audio_info,
        "total_audio_duration_sec": round(sum(a["duration_sec"] for a in audio_info), 2),
    }
    if include_catalog:
        res["_catalog"] = catalog
    return res


def _hg_feature_on() -> bool:
    """Cờ tổng chức năng Mã Biên Tập HGED (tạm vô hiệu hoá từ v0.1.6 — mã nguồn giữ nguyên trong `hg_editing_reg.py`)."""
    try:
        from hg_editing_reg import is_hg_feature_enabled
        return bool(is_hg_feature_enabled())
    except Exception:
        return False


def _execute_edit_job(
    params: Dict[str, Any],
    auto_reload_override: Optional[bool] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """Thực thi 1 tác vụ Auto-Edit (hỗ trợ chọn Timeline cụ thể hoặc tạo Timeline mới trong Project)."""
    global build_capcut_from_plan, import_sources_to_project_bin, ensure_project_timelines_structure, print_capcut_report
    global create_multi_segment_plan, load_source_catalog, print_cut_plan_summary, plan_from_context, export_capcut_context
    try:
        import importlib
        import capcut_context as _cc_mod
        import motion_zoom as _mz_mod
        import plan_cuts as _pc_mod
        import plan_timeline as _pt_mod
        import autograde_capcut as _ag_mod
        import build_capcut as _bc_mod
        _saved_vp_cache = dict(getattr(_bc_mod, "_VIDEO_PROBE_CACHE", {}))
        _saved_al_cache = dict(getattr(_bc_mod, "_AUDIO_LOUDNESS_CACHE", {}))
        importlib.reload(_cc_mod)
        importlib.reload(_mz_mod)
        importlib.reload(_pc_mod)
        importlib.reload(_pt_mod)
        importlib.reload(_ag_mod)
        importlib.reload(_bc_mod)
        _bc_mod._VIDEO_PROBE_CACHE.update(_saved_vp_cache)
        _bc_mod._AUDIO_LOUDNESS_CACHE.update(_saved_al_cache)
        export_capcut_context = _cc_mod.export_capcut_context
        create_multi_segment_plan = _pc_mod.create_multi_segment_plan
        load_source_catalog = _pc_mod.load_source_catalog
        print_cut_plan_summary = _pc_mod.print_cut_plan_summary
        plan_from_context = _pt_mod.plan_from_context
        build_capcut_from_plan = _bc_mod.build_capcut_from_plan
        import_sources_to_project_bin = _bc_mod.import_sources_to_project_bin
        ensure_project_timelines_structure = _bc_mod.ensure_project_timelines_structure
        print_capcut_report = _bc_mod.print_capcut_report
    except Exception:
        pass
    workflow_mode = params.get("workflow_mode", "in_project")
    style = params.get("style", DEFAULT_STYLE)
    cross_dissolve = params.get("cross_dissolve", "auto")
    dissolve_dur = params.get("dissolve_duration")
    dissolve_dur_sec = (
        float(dissolve_dur)
        if (dissolve_dur is not None and str(dissolve_dur).strip() != "" and float(dissolve_dur) > 0)
        else 1.0
    )
    auto_zoom = params.get("auto_zoom", "accurate")
    zoom_easing = (params.get("zoom_easing") or "ease_in_out").strip().lower()
    aspect_ratio = (params.get("aspect_ratio") or "16:9").strip()
    auto_grade = bool(params.get("auto_grade", True))
    color_preset = (params.get("color_preset") or "default_clean").strip().lower()
    lut_path = (params.get("lut_path") or "").strip() or None
    lut_intensity = float(params.get("lut_intensity", 0.85))
    normalize_audio = bool(params.get("normalize_audio", True))
    audio_fade_enabled = bool(params.get("audio_fade", True))
    audio_fade_in_sec = float(params.get("audio_fade_in", 1.0)) if audio_fade_enabled else 0.0
    audio_fade_out_sec = float(params.get("audio_fade_out", 2.5)) if audio_fade_enabled else 0.0
    group_by_location = params.get("group_by_location", True)
    trim_ratio = float(params.get("trim_ratio", 0.15))
    handle_in = float(params.get("handle_in", 1.0))
    handle_out = float(params.get("handle_out", 1.0))
    avoid_repeat = int(params.get("avoid_repeat", 6))
    seed = int(params.get("seed", 7))
    preserve_seed = bool(params.get("preserve_seed", False))
    shotlist_path = str(params.get("shotlist_path") or "").strip()
    fixed_bpm = float(params["fixed_bpm"]) if params.get("fixed_bpm") else None
    reset_draft = bool(params.get("reset_draft", True))
    intro_source_a = bool(params.get("intro_source_a", False))
    source_a_folders = [str(f).strip() for f in (params.get("source_a_folders") or []) if str(f).strip()]
    add_channel_intro = bool(params.get("add_channel_intro", False))
    raw_channel_intro_video = (params.get("channel_intro_video") or "").strip()
    channel_intro_video = (
        raw_channel_intro_video
        if (add_channel_intro and raw_channel_intro_video and os.path.isfile(raw_channel_intro_video))
        else None
    )
    auto_reload = bool(params.get("auto_reload", True)) if auto_reload_override is None else bool(auto_reload_override)
    auto_minimize = bool(params.get("auto_minimize", True))
    extra_source_dirs = [d for d in (params.get("source_dirs") or []) if d and os.path.isdir(d)]
    if intro_source_a:
        for af in source_a_folders:
            if os.path.isdir(af) and af not in extra_source_dirs:
                extra_source_dirs.append(af)
    audio_files = [a for a in (params.get("audio_files") or []) if a and os.path.isfile(a)]
    selected_bins = params.get("selected_bins")
    selected_audio_paths = params.get("selected_audio_paths")
    audio_order_mode = (params.get("audio_order_mode") or "timeline").strip().lower()
    random_audio = bool(params.get("random_audio", False) or audio_order_mode == "random")
    draft_name = (params.get("draft_name") or "").strip() or None
    draft_dir_str = (params.get("draft_dir") or "").strip() or None
    timeline_id = (params.get("timeline_id") or "").strip() or None
    create_new_timeline = bool(params.get("create_new_timeline", False))
    new_timeline_name = (params.get("new_timeline_name") or "").strip() or None

    if timeline_id == "__NEW__":
        create_new_timeline = True
        timeline_id = None

    work_root = WORK_ROOT
    work_root.mkdir(parents=True, exist_ok=True)
    _check_job_control()

    print("=" * 84)
    print(f"  THỢ DỰNG — BẮT ĐẦU QUY TRÌNH AUTO-EDIT ({style.upper()} | SEED={seed})")
    print("=" * 84)

    if workflow_mode == "in_project":
        target_draft_dir = resolve_draft_dir(draft_dir=draft_dir_str, draft_name=draft_name)
        print(f">>> [1/3] Đọc CapCut Project '{target_draft_dir.name}' + Media Bin...")
        _check_job_control()
        ctx = export_capcut_context(
            draft_dir=target_draft_dir,
            source_dirs=extra_source_dirs if extra_source_dirs else None,
            sub_bin="all",
            timeline_fps=TIMELINE_SPEC["fps"],
            timeline_id=timeline_id,
            allow_empty_audio=True,
        )

        all_project_clips = list(ctx.get("clips", []))
        norm_intro_low = os.path.normpath(raw_channel_intro_video).lower() if raw_channel_intro_video else ""
        broll_candidates = [
            c for c in all_project_clips
            if (not norm_intro_low or os.path.normpath(str(c.get("file_path") or "")).lower() != norm_intro_low)
            and str(c.get("bin_name") or c.get("relative_folder") or "").strip().lower() != "channel_intro"
        ]
        ctx["clips"] = broll_candidates
        if isinstance(selected_bins, list):
            allowed_bins = {str(b).strip() for b in selected_bins if str(b).strip()}
            if intro_source_a:
                for af in source_a_folders:
                    allowed_bins.add(Path(af).name if os.path.isdir(af) else af)
            allowed_bins_low = {b.lower() for b in allowed_bins}
            filtered_clips = [
                c for c in broll_candidates
                if (not c.get("from_capcut_meta"))
                or ((c.get("bin_name") or c.get("relative_folder") or "Root") in allowed_bins)
                or (str(c.get("bin_name") or c.get("relative_folder") or "Root").strip().lower() in allowed_bins_low)
                or (Path(str(c.get("file_path") or "")).parent.name.strip().lower() in allowed_bins_low)
            ]
            if not filtered_clips:
                raise RuntimeError("Không có clip nào trong các Folder Source được tick chọn! Hãy tick ít nhất 1 folder hoặc bấm '+ FOLDER' để chọn từ máy tính.")
            ctx["clips"] = filtered_clips
            print(f"    [Folder Filter] Đã chọn {len(allowed_bins)} folder ({', '.join(sorted(allowed_bins))}) -> {len(filtered_clips)} clips")
        elif not ctx.get("clips"):
            raise RuntimeError("Project CapCut hiện chưa có Video Source nào! Hãy bấm '+ FOLDER' để chọn thư mục Video từ PC (sẽ tự động import vào CapCut).")

        fps = float(TIMELINE_SPEC["fps"])
        draft_raw = load_draft_json(target_draft_dir, timeline_id=timeline_id)
        tl_audios: List[Dict] = []
        try:
            tl_audios = extract_audio_from_draft(draft_raw, timeline_fps=fps, draft_dir=None)
        except Exception:
            tl_audios = []
        bin_audios: List[Dict] = []
        try:
            bin_audios = extract_audio_from_draft_meta(target_draft_dir, timeline_fps=fps)
        except Exception:
            bin_audios = []

        all_proj_audios: List[Dict] = list(tl_audios)
        seen_ap = {os.path.normpath(a.get("file_path") or "").lower() for a in all_proj_audios if a.get("file_path")}
        for ba in list(bin_audios) + list(ctx.get("audio", [])):
            fp_l = os.path.normpath(ba.get("file_path") or "").lower() if ba.get("file_path") else ""
            if fp_l and fp_l not in seen_ap:
                seen_ap.add(fp_l)
                all_proj_audios.append(ba)

        # Bổ sung các file nhạc chọn trực tiếp từ PC (`audio_files` / `selected_audio_paths`) để tự động import vào CapCut
        pc_audio_candidates: List[str] = list(audio_files)
        if isinstance(selected_audio_paths, list):
            for p in selected_audio_paths:
                if p and os.path.isfile(p) and p not in pc_audio_candidates:
                    pc_audio_candidates.append(p)
        for pc_af in pc_audio_candidates:
            np_low = os.path.normpath(pc_af).lower()
            if np_low not in seen_ap and os.path.isfile(pc_af):
                dur_sec = 0.0
                try:
                    import av
                    cont = av.open(pc_af)
                    if cont.duration:
                        dur_sec = float(cont.duration) / 1_000_000.0
                    cont.close()
                except Exception:
                    pass
                if dur_sec <= 0.1:
                    dur_sec = 180.0
                dur_f = max(1, int(round(dur_sec * fps)))
                seen_ap.add(np_low)
                all_proj_audios.append({
                    "name": Path(pc_af).name,
                    "file_path": os.path.normpath(pc_af),
                    "media_id": "",
                    "record_start_frame": 0,
                    "record_end_frame": dur_f,
                    "record_offset_frames": 0,
                    "duration_frames": dur_f,
                    "duration_sec": round(dur_sec, 4),
                    "source_start_frame": 0,
                    "source_start_sec": 0.0,
                    "start_offset_sec": 0.0,
                    "source_fps": fps,
                })

        chosen_audios: List[Dict] = []
        if audio_order_mode == "timeline" and tl_audios and not random_audio:
            if isinstance(selected_audio_paths, list) and len(selected_audio_paths) > 0:
                sel_set = {os.path.normpath(p).lower() for p in selected_audio_paths if p}
                chosen_audios = [
                    a for a in tl_audios
                    if os.path.normpath(a.get("file_path") or "").lower() in sel_set
                ]
                in_chosen = {os.path.normpath(a.get("file_path") or "").lower() for a in chosen_audios}
                for p in selected_audio_paths:
                    np_low = os.path.normpath(p).lower()
                    if np_low not in in_chosen:
                        for cand in all_proj_audios:
                            if os.path.normpath(cand.get("file_path") or "").lower() == np_low:
                                chosen_audios.append(dict(cand))
                                in_chosen.add(np_low)
                                break
            else:
                chosen_audios = list(tl_audios)
        else:
            if isinstance(selected_audio_paths, list) and len(selected_audio_paths) > 0:
                by_path = {os.path.normpath(a.get("file_path") or "").lower(): a for a in all_proj_audios if a.get("file_path")}
                for p in selected_audio_paths:
                    np_low = os.path.normpath(p).lower()
                    if np_low in by_path:
                        chosen_audios.append(dict(by_path[np_low]))
            if not chosen_audios:
                chosen_audios = list(all_proj_audios)

            if random_audio and len(chosen_audios) > 1:
                rng_audio = random.Random()
                rng_audio.shuffle(chosen_audios)
                names_str = " -> ".join(a.get("name", "") for a in chosen_audios)
                print(f"    [Random Audio] Đã đảo ngẫu nhiên thứ tự {len(chosen_audios)} bài nhạc: {names_str}")

        if not chosen_audios:
            raise RuntimeError("Project chưa có bài nhạc nào! Hãy bấm '+ NHẠC' để chọn nhạc từ máy tính (sẽ tự động import vào CapCut) hoặc kéo nhạc vào Project.")

        tl_exact_match = (
            bool(tl_audios)
            and not create_new_timeline
            and not random_audio
            and audio_order_mode == "timeline"
            and len(chosen_audios) == len(tl_audios)
            and all(
                os.path.normpath(chosen_audios[i].get("file_path") or "").lower()
                == os.path.normpath(tl_audios[i].get("file_path") or "").lower()
                for i in range(len(tl_audios))
            )
        )

        if not tl_exact_match:
            cur_f = 0
            rebuilt_audios: List[Dict] = []
            for a in chosen_audios:
                ac = dict(a)
                dur_s = float(ac.get("duration_sec") or 0.0)
                dur_f = max(1, int(round(dur_s * fps)))
                ac["record_start_frame"] = cur_f
                ac["record_end_frame"] = cur_f + dur_f
                ac["record_offset_frames"] = cur_f
                ac["duration_frames"] = dur_f
                cur_f += dur_f
                rebuilt_audios.append(ac)
            ctx["audio"] = rebuilt_audios
            ctx["timeline"]["end_frame"] = cur_f
            ctx["timeline"]["duration_frames"] = cur_f
            ctx["timeline"]["duration_sec"] = round(cur_f / fps, 4)
            print(f"    [Audio Order] Chế độ '{audio_order_mode.upper()}' -> Cập nhật & Import {len(rebuilt_audios)} bài nhạc vào CapCut")
        else:
            ctx["audio"] = chosen_audios
            print(f"    [Audio Order] Giữ nguyên thứ tự {len(chosen_audios)} đoạn nhạc đã xếp sẵn trên Timeline CapCut")

        (work_root / "capcut_context.json").write_text(
            json.dumps(ctx, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(
            f"    Project '{ctx['timeline']['name']}' | {len(ctx['audio'])} bài nhạc | "
            f"{len(ctx['clips'])} source clips"
        )

        print(f">>> [2/3] Phân tích âm học ({style}) & lập bảng phân cảnh...")
        _check_job_control()
        plan = plan_from_context(
            ctx,
            style=style,
            work_dir=str(work_root),
            avoid_repeat=avoid_repeat,
            seed=seed,
            fixed_bpm=fixed_bpm,
            trim_ratio=trim_ratio,
            handle_in=handle_in,
            handle_out=handle_out,
            group_by_location=group_by_location,
            cross_dissolve=cross_dissolve,
            dissolve_duration_sec=dissolve_dur_sec,
            intro_source_a=intro_source_a,
            source_a_folders=source_a_folders,
            preserve_seed=preserve_seed,
            shotlist_path=shotlist_path,
        )
        plan["auto_sfx_mode"] = str(params.get("auto_sfx_mode") or "off").strip().lower()
        print_cut_plan_summary(plan, preview=12)

        _check_job_control()
        print(">>> [3/3] Tự động Import Source/Audio mới & Ghi Timeline 4K 24fps vào CapCut...")
        rep = build_capcut_from_plan(
            plan,
            into_draft=True,
            draft_dir=str(target_draft_dir),
            width=TIMELINE_SPEC["width"],
            height=TIMELINE_SPEC["height"],
            fps=TIMELINE_SPEC["fps"],
            mismatch=TIMELINE_SPEC["mismatch"],
            catalog=all_project_clips,
            source_roots=extra_source_dirs if extra_source_dirs else None,
            reset_draft=reset_draft,
            auto_zoom=auto_zoom,
            zoom_easing=zoom_easing,
            motion_cache_path=str(work_root / "motion_cache.json"),
            auto_reload=auto_reload,
            auto_minimize=auto_minimize,
            cross_dissolve=cross_dissolve,
            dissolve_duration_sec=dissolve_dur_sec,
            keep_existing_audio_track=tl_exact_match,
            timeline_id=timeline_id,
            create_new_timeline=create_new_timeline,
            new_timeline_name=new_timeline_name,
            aspect_ratio=aspect_ratio,
            color_preset=color_preset,
            lut_path=lut_path,
            lut_intensity=lut_intensity,
            auto_grade=auto_grade,
            normalize_audio=normalize_audio,
            audio_fade_in_sec=audio_fade_in_sec,
            audio_fade_out_sec=audio_fade_out_sec,
            channel_intro_video=channel_intro_video,
        )
    else:
        print(">>> [1/3] Quét kho Video Source 4K & File Nhạc từ PC (tự động import vào CapCut)...")
        catalog: List[Dict] = []
        if extra_source_dirs:
            catalog = load_source_catalog(source_dirs=extra_source_dirs, min_duration=1.5)
        target_existing_dir: Optional[Path] = None
        if not draft_name:
            try:
                target_existing_dir = resolve_draft_dir(draft_dir=draft_dir_str, draft_name=None)
            except Exception:
                target_existing_dir = None
        elif draft_dir_str:
            try:
                cand_d = Path(draft_dir_str)
                if cand_d.exists() and cand_d.name.lower() == draft_name.lower():
                    target_existing_dir = cand_d
            except Exception:
                pass

        if target_existing_dir and not reset_draft and not catalog:
            try:
                meta_cat = extract_catalog_from_draft_meta(target_existing_dir, min_duration=1.5, default_fps=TIMELINE_SPEC["fps"])
                if isinstance(selected_bins, list) and len(selected_bins) > 0:
                    allowed_bins = {str(b).strip() for b in selected_bins if str(b).strip()}
                    meta_cat = [
                        mc for mc in meta_cat
                        if (mc.get("bin_name") or mc.get("relative_folder") or "Root") in allowed_bins
                    ]
                catalog.extend(meta_cat)
            except Exception:
                pass
        if not catalog:
            raise RuntimeError("Chưa có kho Video Source nào! Hãy bấm '+ THÊM FOLDER' để chọn thư mục Video Source từ máy tính.")
        if isinstance(selected_audio_paths, list) and len(selected_audio_paths) > 0:
            valid_sel = [p for p in selected_audio_paths if p and os.path.isfile(p)]
            if valid_sel:
                audio_files = valid_sel
        if not audio_files and target_existing_dir:
            try:
                fallback_a = extract_audio_from_draft_meta(target_existing_dir, timeline_fps=TIMELINE_SPEC["fps"])
                audio_files = [a["file_path"] for a in fallback_a if a.get("file_path") and os.path.isfile(a["file_path"])]
            except Exception:
                pass
        if not audio_files:
            raise RuntimeError("Chưa chọn file nhạc Audio (.mp3/.wav/.flac)! Hãy bấm '+ CHỌN FILE NHẠC' từ máy tính.")

        if random_audio and len(audio_files) > 1:
            rng_audio = random.Random()
            rng_audio.shuffle(audio_files)
            print(f"    [Random Audio] Đã đảo ngẫu nhiên thứ tự {len(audio_files)} bài nhạc: " + " -> ".join(Path(p).name for p in audio_files))

        genre_prof = "relax_wave" if style in ("relax", "wave_relax", "classical_relax") else "deep_house"
        segments = []
        rec_offset_frames = 0
        fps = float(TIMELINE_SPEC["fps"])
        for idx, audio_path in enumerate(audio_files):
            _check_job_control()
            print(f">>> [2/3] Phân tích ({genre_prof}) bài {idx + 1}/{len(audio_files)}: {Path(audio_path).name}...")
            md = analyze_deep_house_track(
                audio_path,
                fixed_bpm=fixed_bpm,
                genre_profile=genre_prof,
            )
            (work_root / f"music_analysis_{idx + 1}.json").write_text(
                json.dumps(md, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            dur_frames = int(round(float(md["duration"]) * fps))
            segments.append({
                "music_data": md,
                "record_offset_frames": rec_offset_frames,
                "duration_frames": dur_frames,
                "label": Path(audio_path).name,
                "audio_media_id": "",
            })
            rec_offset_frames += dur_frames

        _check_job_control()
        if str(style or "").strip().lower() == "story" or (shotlist_path and os.path.isfile(shotlist_path)):
            local_ctx = {
                "timeline": {
                    "name": draft_name or (target_existing_dir.name if target_existing_dir else "Story_Timeline"),
                    "fps": fps,
                    "start_frame": 0,
                    "end_frame": rec_offset_frames,
                    "duration_frames": rec_offset_frames,
                    "duration_sec": round(rec_offset_frames / fps, 4),
                    "draft_dir": str(target_existing_dir) if target_existing_dir else "",
                },
                "audio": [
                    {
                        "name": s["label"],
                        "file_path": s["music_data"].get("audio_path", audio_files[i] if i < len(audio_files) else ""),
                        "record_offset_frames": s["record_offset_frames"],
                        "duration_frames": s["duration_frames"],
                        "duration_sec": round(s["duration_frames"] / fps, 4),
                    }
                    for i, s in enumerate(segments)
                ],
                "clips": catalog,
            }
            plan = plan_from_context(
                local_ctx,
                style="story",
                work_dir=str(work_root),
                seed=seed,
                shotlist_path=shotlist_path,
            )
        else:
            plan = create_multi_segment_plan(
                segments,
                catalog,
                timeline_fps=fps,
                style=style,
                handle_in_sec=handle_in,
                handle_out_sec=handle_out,
                avoid_repeat_window=avoid_repeat,
                seed=seed,
                trim_ratio=trim_ratio,
                group_by_location=group_by_location,
                cross_dissolve=cross_dissolve,
                dissolve_duration_sec=dissolve_dur_sec,
                intro_source_a=intro_source_a,
                source_a_folders=source_a_folders,
                preserve_seed=preserve_seed,
            )
        print_cut_plan_summary(plan, preview=12)

        _check_job_control()
        print(">>> [3/3] Tự động Import toàn bộ Source & Audio từ PC vào CapCut Project (4K UHD @ 24fps)...")
        into_existing = bool(target_existing_dir is not None)
        plan["auto_sfx_mode"] = str(params.get("auto_sfx_mode") or "off").strip().lower()
        rep = build_capcut_from_plan(
            plan,
            into_draft=into_existing,
            draft_dir=str(target_existing_dir) if target_existing_dir else draft_dir_str,
            draft_name=draft_name,
            width=TIMELINE_SPEC["width"],
            height=TIMELINE_SPEC["height"],
            fps=TIMELINE_SPEC["fps"],
            mismatch=TIMELINE_SPEC["mismatch"],
            catalog=catalog,
            source_roots=extra_source_dirs if extra_source_dirs else None,
            reset_draft=reset_draft,
            auto_zoom=auto_zoom,
            zoom_easing=zoom_easing,
            motion_cache_path=str(work_root / "motion_cache.json"),
            auto_reload=auto_reload,
            auto_minimize=auto_minimize,
            cross_dissolve=cross_dissolve,
            dissolve_duration_sec=dissolve_dur_sec,
            keep_existing_audio_track=False,
            timeline_id=timeline_id,
            create_new_timeline=create_new_timeline,
            new_timeline_name=new_timeline_name,
            aspect_ratio=aspect_ratio,
            color_preset=color_preset,
            lut_path=lut_path,
            lut_intensity=lut_intensity,
            auto_grade=auto_grade,
            normalize_audio=normalize_audio,
            audio_fade_in_sec=audio_fade_in_sec,
            audio_fade_out_sec=audio_fade_out_sec,
            channel_intro_video=channel_intro_video,
        )

    (work_root / "cut_list.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    (work_root / "build_capcut_report.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
    print_capcut_report(rep)
    return plan, rep, seed


def _run_edit_worker(params: Dict[str, Any], job_id: Optional[int] = None) -> None:
    if job_id is None:
        job_id = ACTIVE_JOB_ID
    threading.current_thread().job_id = job_id  # type: ignore[attr-defined]
    orig_out, orig_err = sys.stdout, sys.stderr
    sys.stdout = _JobLogStream(orig_out)
    sys.stderr = _JobLogStream(orig_err)
    t0 = time.time()

    try:
        plan, rep, seed = _execute_edit_job(params)
        elapsed = round(time.time() - t0, 2)
        next_seed = random.randint(100, 9999)
        while next_seed == seed:
            next_seed = random.randint(100, 9999)
        timelines_after = []
        try:
            if rep.get("draft_dir"):
                timelines_after = list_project_timelines(Path(rep["draft_dir"]))
        except Exception:
            pass
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["phase"] = "HOÀN TẤT"
            JOB_STATE["progress"] = 100
            JOB_STATE["elapsed_sec"] = elapsed
            JOB_STATE["status_text"] = (
                f"Đã dựng xong '{rep.get('draft_name')}' [{rep.get('timeline_name', 'Timeline 01')}] "
                f"({rep.get('video_segments')} cảnh, {rep.get('transitions_inserted', 0)} Cross Dissolve) trong {elapsed}s!"
            )
            JOB_STATE["result"] = {
                "next_seed": next_seed,
                "report": rep,
                "timeline_id": rep.get("timeline_id"),
                "timeline_name": rep.get("timeline_name"),
                "timelines": timelines_after,
                "plan_summary": {
                    "style": plan.get("style"),
                    "audio_name": plan.get("audio_name"),
                    "bpm": plan.get("bpm"),
                    "total_duration_sec": plan.get("total_duration_sec"),
                    "cuts_count": len(plan.get("cuts", [])),
                    "transitions_count": rep.get("transitions_inserted", 0),
                    "zoom_cuts_count": rep.get("static_cuts", 0),
                    "cuts": [
                        {
                            "cut_index": c.get("cut_index"),
                            "section": c.get("section"),
                            "clip_name": c.get("clip_name"),
                            "location": c.get("location") or c.get("relative_folder") or "",
                            "relative_folder": c.get("relative_folder") or c.get("location") or "",
                            "duration_sec": round(float(c.get("duration_sec", 0)), 2),
                            "record_in_sec": round(float(c.get("record_in_sec", 0)), 2),
                            "record_out_sec": round(float(c.get("record_out_sec", 0)), 2),
                            "transition_out": c.get("transition_out"),
                            "auto_zoom": c.get("auto_zoom"),
                        }
                        for c in plan.get("cuts", [])[:160]
                    ],
                },
            }
    except JobCancelledError as c_exc:
        print(f"\n[ĐÃ DỪNG TÁC VỤ]: {c_exc}")
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["progress"] = 0
            JOB_STATE["phase"] = "ĐÃ DỪNG TÁC VỤ"
            JOB_STATE["error"] = None
            JOB_STATE["status_text"] = "⏹ Đã chấm dứt tác vụ dựng phim."
    except Exception as exc:
        tb = traceback.format_exc()
        print(f"\n[LỖI HỆ THỐNG]: {exc}\n{tb}")
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["phase"] = "LỖI XỬ LÝ"
            JOB_STATE["error"] = str(exc)
            JOB_STATE["status_text"] = f"Lỗi: {exc}"
    finally:
        _kill_active_subproc()
        sys.stdout = orig_out
        sys.stderr = orig_err


def _get_capcut_render_engine_exe() -> str:
    """
    Ưu tiên sử dụng trực tiếp bộ Render Engine nội bộ của CapCut PC (`CapCut/Apps/<version>/ffmpeg.exe`)
    hỗ trợ đầy đủ GPU NVIDIA NVENC / Intel QSV / AMD AMF / MediaFoundation và giải mã Apple ProRes 10-bit.
    """
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates: List[Path] = []
    if local_app:
        apps_dir = Path(local_app) / "CapCut" / "Apps"
        try:
            if apps_dir.exists():
                for sub in sorted(apps_dir.iterdir(), key=lambda p: p.name, reverse=True):
                    if sub.is_dir():
                        ff = sub / "ffmpeg.exe"
                        if ff.exists() and ff.is_file():
                            candidates.append(ff)
        except Exception:
            pass
    default_apps = Path(r"C:\Users\PC\AppData\Local\CapCut\Apps")
    try:
        if default_apps.exists() and default_apps not in [c.parent.parent for c in candidates]:
            for sub in sorted(default_apps.iterdir(), key=lambda p: p.name, reverse=True):
                if sub.is_dir():
                    ff = sub / "ffmpeg.exe"
                    if ff.exists() and ff.is_file():
                        candidates.append(ff)
    except Exception:
        pass

    for c in candidates:
        return str(c)

    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        cand = Path(r"C:\Program Files\BSKL\RenderEngine\Lib\site-packages\imageio_ffmpeg\binaries\ffmpeg-win64-v4.2.2.exe")
        if cand.exists():
            return str(cand)
        return "ffmpeg"


_CACHED_ENCODER_INFO: Optional[Tuple[str, str, List[str]]] = None
_CACHED_DENOISE_SUPPORT: Dict[str, str] = {}


def _detect_capcut_denoise_filter(ffmpeg_exe: str, is_4k: bool) -> str:
    """
    Tự động dò bộ lọc khử nhiễu hạt thời gian-không gian tương thích với bản build FFmpeg (LGPL của CapCut hoặc GPL):
      - Ưu tiên 1: `atadenoise` (chuẩn LGPL có sẵn trong `CapCut/Apps/.../ffmpeg.exe`, khử nhiễu nhấp nháy giữa các frame mà giữ nguyên 100% độ nét cạnh).
      - Ưu tiên 2: `hqdn3d` (cho bản FFmpeg GPL).
    """
    mode_key = f"{ffmpeg_exe}|{'4k' if is_4k else '1080p'}"
    if mode_key in _CACHED_DENOISE_SUPPORT:
        return _CACHED_DENOISE_SUPPORT[mode_key]

    candidates = (
        (
            "atadenoise=0a=0.015:0b=0.030:1a=0.022:1b=0.045:2a=0.022:2b=0.045:s=5"
            if is_4k
            else "atadenoise=0a=0.026:0b=0.052:1a=0.036:1b=0.070:2a=0.036:2b=0.070:s=7"
        ),
        ("hqdn3d=0.9:0.7:1.8:1.4" if is_4k else "hqdn3d=1.6:1.3:3.2:2.6"),
    )
    for flt in candidates:
        try:
            chk = subprocess.run(
                [
                    ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=128x128:r=24:d=0.1",
                    "-vf", flt, "-frames:v", "2", "-f", "null", "-",
                ],
                capture_output=True,
                timeout=6,
                creationflags=NO_WINDOW_FLAG,
            )
            if chk.returncode == 0:
                _CACHED_DENOISE_SUPPORT[mode_key] = flt
                return flt
        except Exception:
            continue

    _CACHED_DENOISE_SUPPORT[mode_key] = ""
    return ""


def _detect_capcut_video_encoder(ffmpeg_exe: str, target_w: int) -> Tuple[str, List[str]]:
    """
    Tự động dò và KIỂM THỬ THỰC TẾ bộ tham số mã hóa H.264 phần cứng tốt nhất (NVENC AQ -> QSV -> AMF -> libx264 High):
      - Bật High Profile + VBR + Spatial/Temporal Adaptive Quantization (`-spatial-aq 1 -temporal-aq 1`)
        để phân bổ bit tối ưu cho vùng tối, mặt nước và chuyển sắc mịn, triệt tiêu mosquito/shadow noise.
      - Kiểm thử nguyên vẹn danh sách cờ (`args`) với `ffmpeg_exe` hiện tại để tương thích cả FFmpeg 5/6 (`-preset p5`)
        lẫn FFmpeg 4.2 (`-preset slow`), không bao giờ rơi xuống fallback kém chất lượng do lệch tên preset.
    """
    global _CACHED_ENCODER_INFO
    is_4k = target_w >= 3840
    bitrate = "80000k" if is_4k else "30000k"
    maxrate = "95000k" if is_4k else "35000k"
    bufsize = "160000k" if is_4k else "60000k"
    cq_val = "18" if is_4k else "19"
    br_label = "80K VBR-AQ H.264" if is_4k else "30K VBR-AQ H.264"

    def _build_args(enc_variant: str) -> Tuple[str, List[str]]:
        if enc_variant == "h264_nvenc_p5_aq":
            return (
                f"GPU NVIDIA NVENC AQ ({br_label})",
                [
                    "-c:v", "h264_nvenc", "-preset", "p5", "-profile:v", "high",
                    "-rc", "vbr", "-cq", cq_val, "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize,
                    "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
                ],
            )
        if enc_variant == "h264_nvenc_slow_aq":
            return (
                f"GPU NVIDIA NVENC AQ ({br_label})",
                [
                    "-c:v", "h264_nvenc", "-preset", "slow", "-profile:v", "high",
                    "-rc", "vbr", "-cq", cq_val, "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize,
                    "-spatial-aq", "1", "-temporal-aq", "1", "-aq-strength", "8",
                ],
            )
        if enc_variant == "h264_nvenc_basic":
            return (
                f"GPU NVIDIA NVENC ({br_label})",
                [
                    "-c:v", "h264_nvenc", "-preset", "medium", "-profile:v", "high",
                    "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize,
                ],
            )
        if enc_variant == "h264_qsv":
            return (
                f"GPU Intel QSV ({br_label})",
                ["-c:v", "h264_qsv", "-profile:v", "high", "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize],
            )
        if enc_variant == "h264_amf":
            return (
                f"GPU AMD AMF ({br_label})",
                ["-c:v", "h264_amf", "-profile:v", "high", "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", bufsize],
            )
        if enc_variant == "libx264":
            return (
                f"CPU x264 High ({br_label})",
                [
                    "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high",
                    "-crf", "17", "-maxrate", maxrate, "-bufsize", bufsize,
                ],
            )
        return (
            f"Windows MediaFoundation ({br_label})",
            ["-c:v", "h264_mf", "-b:v", bitrate],
        )

    if _CACHED_ENCODER_INFO and _CACHED_ENCODER_INFO[0] == ffmpeg_exe:
        return _build_args(_CACHED_ENCODER_INFO[1])

    probe_order = (
        "h264_nvenc_p5_aq",
        "h264_nvenc_slow_aq",
        "h264_nvenc_basic",
        "h264_qsv",
        "h264_amf",
        "libx264",
        "h264_mf",
    )
    for variant in probe_order:
        try:
            label, test_args = _build_args(variant)
            chk = subprocess.run(
                [
                    ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=256x256:r=24:d=0.1",
                    "-pix_fmt", "yuv420p",
                    *test_args, "-f", "null", "-",
                ],
                capture_output=True,
                timeout=8,
                creationflags=NO_WINDOW_FLAG,
            )
            if chk.returncode == 0:
                _CACHED_ENCODER_INFO = (ffmpeg_exe, variant, test_args)
                return label, test_args
        except Exception:
            continue

    return _build_args("libx264")


def _resolve_media_path(raw_path: str, draft_dir: Optional[Path] = None) -> str:
    """
    Chuẩn hoá và tự động dò tìm đường dẫn file media (Video/Audio/LUT) trên Timeline CapCut:
      - Giải mã placeholder `##_draftpath_placeholder_..._##` của CapCut.
      - Chuẩn hoá dấu gạch chéo UNC (`//host/share/...` -> `\\\\host\\share\\...`) và đường dẫn ổ đĩa.
      - Nếu đường dẫn UNC mạng `\\\\host\\share\\...` bị ẩn hoặc được ánh xạ sang ổ đĩa локаl/mạng (`G:\\`, `D:\\`...),
        tự động dò qua các ổ đĩa hiện có để đảm bảo không bao giờ mất kết nối file nguồn khi xuất MP4.
    """
    if not raw_path:
        return ""
    p = str(raw_path).strip()
    if p.startswith("##_draftpath_placeholder_") and "##" in p[2:]:
        end_idx = p.find("##", 2) + 2
        rel_part = p[end_idx:].lstrip("/\\")
        if draft_dir is not None:
            cand_draft = draft_dir / rel_part
            if cand_draft.is_file():
                return str(cand_draft)
        p = rel_part

    if p.startswith("//"):
        p = "\\\\" + p.lstrip("/").replace("/", "\\")
    elif "/" in p and (len(p) >= 2 and p[1] == ":"):
        p = p.replace("/", "\\")

    try:
        if os.path.isfile(p):
            return p
    except Exception:
        pass

    # Dự phòng ánh xạ giữa đường dẫn UNC (\\host\share\subpath) và ổ đĩa (G:\share\subpath hoặc G:\subpath)
    rel_candidates: List[str] = []
    norm_p = p.replace("/", "\\")
    if norm_p.startswith("\\\\"):
        parts = norm_p.lstrip("\\").split("\\", 1)
        if len(parts) == 2 and parts[1]:
            share_and_rest = parts[1]
            rel_candidates.append(share_and_rest)
            if "\\" in share_and_rest:
                rel_candidates.append(share_and_rest.split("\\", 1)[1])
    elif len(norm_p) >= 3 and norm_p[1:3] == ":\\":
        rest = norm_p[3:]
        if rest:
            rel_candidates.append(rest)
            if "\\" in rest:
                rel_candidates.append(rest.split("\\", 1)[1])

    if rel_candidates:
        for drv in "GHIJDEFKLMNOPQRSTUVWXYZC":
            drv_root = f"{drv}:\\"
            try:
                if not os.path.exists(drv_root):
                    continue
            except Exception:
                continue
            for rel in rel_candidates:
                cand = f"{drv_root}{rel}"
                try:
                    if os.path.isfile(cand):
                        return cand
                except Exception:
                    continue

    return p


def _extract_hsl_channel_id(item: Dict[str, Any], default_id: int = 0) -> int:
    """
    Trích xuất mã kênh màu HSL (1..8) an toàn cho cả 2 định dạng dữ liệu:
      - Định dạng Preset / AutoGrade nội bộ: `{"type": 2, "h": -4, "s": 16, "l": 0}`
      - Định dạng `materials["hsl"]` trong `draft_content.json` CapCut 9.x:
        `{"id": "...", "type": "hsl", "hsl_color_type": 2, "hue": -4, "saturation": 16, "lightness": 0}`
        (nơi `type == "hsl"` là chuỗi định danh material, không phải số nguyên!).
    """
    raw_ct = item.get("hsl_color_type")
    if isinstance(raw_ct, (int, float)) and not isinstance(raw_ct, bool):
        return int(raw_ct)
    if isinstance(raw_ct, str) and raw_ct.strip().lstrip("-").isdigit():
        return int(raw_ct.strip())
    raw_t = item.get("type")
    if isinstance(raw_t, (int, float)) and not isinstance(raw_t, bool):
        return int(raw_t)
    if isinstance(raw_t, str) and raw_t.strip().lstrip("-").isdigit():
        return int(raw_t.strip())
    return int(default_id)


def _make_segment_grade_signature(
    brightness: float = 0.0,
    contrast: float = 0.0,
    saturation: float = 0.0,
    temperature: float = 0.0,
    tint: float = 0.0,
    white: float = 0.0,
    black: float = 0.0,
    shadow: float = 0.0,
    hsl_list: Optional[List[Dict[str, Any]]] = None,
    size: int = 33,
) -> str:
    """Tạo khoá chữ ký chuẩn hoá cho bộ thông số màu của segment để tái sử dụng file `.cube` trùng nhau."""
    hsl_parts: List[str] = []
    if hsl_list:
        for idx_h, item in enumerate(hsl_list):
            if not isinstance(item, dict):
                continue
            ch_t = _extract_hsl_channel_id(item, idx_h + 1)
            hv = round(float(item.get("h") if "h" in item else (item.get("hue") or 0.0)), 2)
            sv = round(float(item.get("s") if "s" in item else (item.get("saturation") or 0.0)), 2)
            lv = round(float(item.get("l") if "l" in item else (item.get("lightness") or 0.0)), 2)
            if abs(hv) >= 0.25 or abs(sv) >= 0.25 or abs(lv) >= 0.25:
                hsl_parts.append(f"{ch_t}:{hv}:{sv}:{lv}")
    hsl_sig = ";".join(sorted(hsl_parts))
    return (
        f"s{int(size)}|"
        f"{round(float(brightness), 4)}|{round(float(contrast), 4)}|{round(float(saturation), 4)}|"
        f"{round(float(temperature), 4)}|{round(float(tint), 4)}|{round(float(white), 4)}|"
        f"{round(float(black), 4)}|{round(float(shadow), 4)}|{hsl_sig}"
    )


def _segment_needs_shadow_denoise(
    brightness: float = 0.0,
    shadow: float = 0.0,
    black: float = 0.0,
) -> bool:
    """
    Chỉ kích hoạt lọc nhiễu thời gian `atadenoise` (7 frames) + đường ống 16-bit `rgb48le` cho các cảnh tối /
    thiếu sáng được nâng vùng tối (`shadow + black > 0.035` hoặc `brightness > 0.06` hoặc `shadow > 0.045`).
    Các cảnh ban ngày đủ sáng (~75-85% timeline) đi luồng nhanh `rgb24` không bị nghẽn bộ đệm 7 frames!
    """
    return bool(
        (float(shadow) + float(black) > 0.035)
        or (float(brightness) > 0.06)
        or (float(shadow) > 0.045)
    )


def _build_segment_render_vf(
    scaled_w: int,
    scaled_h: int,
    target_w: int,
    target_h: int,
    fps: int,
    is_4k_enc: bool,
    denoise_flt: str,
    seg_color_vfs: List[str],
    brightness: float = 0.0,
    shadow: float = 0.0,
    black: float = 0.0,
) -> Tuple[str, str, bool]:
    """
    Xây dựng chuỗi filter `(vf_chain, vf_plain, needs_shadow_denoise)` tối ưu tốc độ & chất lượng:
      - Cảnh tối / nâng shadow (`needs_shadow_denoise=True`): bật `atadenoise` + `rgb48le` + `sws_dither=bayer`
        khử sạch 100% hạt muỗi vùng tối.
      - Cảnh đủ sáng (`needs_shadow_denoise=False`): bỏ qua `atadenoise`, dùng `rgb24` + `area+accurate_rnd`
        giúp tốc độ lọc khung hình trên CPU tăng gấp ~2.5-3 lần để nuôi tối đa GPU NVENC.
    """
    needs_dn = _segment_needs_shadow_denoise(brightness=brightness, shadow=shadow, black=black)
    if needs_dn:
        sws_scale_flags = (
            "spline+accurate_rnd+full_chroma_int+full_chroma_inp"
            if is_4k_enc
            else "area+accurate_rnd+full_chroma_int+full_chroma_inp"
        )
        sws_out_flags = "spline+accurate_rnd+full_chroma_int"
        dn_list = [denoise_flt] if denoise_flt else []
        lut_pix_fmt = "rgb48le"
    else:
        sws_scale_flags = "bicubic+accurate_rnd" if is_4k_enc else "area+accurate_rnd"
        sws_out_flags = "fast_bilinear" if is_4k_enc else "bicubic+accurate_rnd"
        dn_list = []
        lut_pix_fmt = "rgb24"

    vf_plain = ",".join([
        f"scale={scaled_w}:{scaled_h}:force_original_aspect_ratio=increase:flags={sws_scale_flags}:in_color_matrix=auto:out_color_matrix=bt709:out_range=tv:sws_dither=bayer",
        f"crop={target_w}:{target_h}",
        *dn_list,
        f"fps={fps}",
        "format=yuv420p",
    ])
    if seg_color_vfs:
        vf_chain = ",".join([
            f"scale={scaled_w}:{scaled_h}:force_original_aspect_ratio=increase:flags={sws_scale_flags}:in_color_matrix=auto:out_color_matrix=bt709",
            f"crop={target_w}:{target_h}",
            *dn_list,
            f"format={lut_pix_fmt}",
            *seg_color_vfs,
            f"scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv:flags={sws_out_flags}:sws_dither=bayer",
            f"fps={fps}",
            "format=yuv420p",
        ])
    else:
        vf_chain = vf_plain
    return vf_chain, vf_plain, needs_dn


def _write_segment_grade_cube_lut(
    out_cube_path: Path,
    brightness: float = 0.0,
    contrast: float = 0.0,
    saturation: float = 0.0,
    temperature: float = 0.0,
    tint: float = 0.0,
    white: float = 0.0,
    black: float = 0.0,
    shadow: float = 0.0,
    hsl_list: Optional[List[Dict[str, Any]]] = None,
    size: int = 33,
) -> Optional[Path]:
    """
    Tạo file 3D LUT `.cube` (33x33x33) cho từng phân cảnh từ bộ thông số LumiHub + HSL 8 kênh trên Timeline CapCut.
    Sử dụng chính xác hàm truyền `apply_capcut_lumihub_to_rgb` của CapCut Monitor kết hợp bộ lọc `lut3d`
    chuẩn LGPL trong `CapCut/Apps/<version>/ffmpeg.exe`, đảm bảo video xuất ra khớp 1:1 với Monitor CapCut.
    """
    has_hsl = bool(
        hsl_list
        and any(
            abs(float(item.get("h") if "h" in item else (item.get("hue") or 0.0))) >= 0.5
            or abs(float(item.get("s") if "s" in item else (item.get("saturation") or 0.0))) >= 0.5
            or abs(float(item.get("l") if "l" in item else (item.get("lightness") or 0.0))) >= 0.5
            for item in hsl_list
            if isinstance(item, dict)
        )
    )
    if (
        all(
            abs(v) < 1e-3
            for v in (brightness, contrast, saturation, temperature, tint, white, black, shadow)
        )
        and not has_hsl
    ):
        return None
    try:
        import numpy as np

        grid = np.linspace(0.0, 1.0, size, dtype=np.float32)
        b_g, g_g, r_g = np.meshgrid(grid, grid, grid, indexing="ij")
        rgb = np.stack([r_g, g_g, b_g], axis=-1).reshape(-1, 3)

        lumihub_cfg = {
            "brightness": float(brightness),
            "contrast": float(contrast),
            "saturation": float(saturation),
            "temperature": float(temperature),
            "tone": float(tint),
            "white": float(white),
            "black": float(black),
            "shadow": float(shadow),
            "hsl": hsl_list or [],
        }
        try:
            from autograde_capcut import apply_capcut_lumihub_to_rgb

            rgb = apply_capcut_lumihub_to_rgb(rgb, lumihub_cfg)
        except Exception:
            if abs(temperature) > 1e-4 or abs(tint) > 1e-4:
                wb_w = 0.25 + 0.75 * (1.0 - (2.0 * rgb - 1.0) ** 2)
                dr = (temperature * 0.26 + tint * 0.11) * wb_w[:, 0]
                dg = (-tint * 0.15) * wb_w[:, 1]
                db = (-temperature * 0.26 + tint * 0.11) * wb_w[:, 2]
                dy_wb = 0.2126 * dr + 0.7152 * dg + 0.0722 * db
                rgb[:, 0] = rgb[:, 0] + (dr - dy_wb)
                rgb[:, 1] = rgb[:, 1] + (dg - dy_wb)
                rgb[:, 2] = rgb[:, 2] + (db - dy_wb)
                rgb = np.clip(rgb, 0.0, 1.0)
            if abs(brightness) > 1e-4:
                br_curve = 0.42 * (0.32 + 0.68 * 4.0 * rgb * (1.0 - rgb))
                rgb = np.clip(rgb + brightness * br_curve, 0.0, 1.0)
            if abs(shadow) > 1e-4:
                y_cur = 0.2126 * rgb[:, 0:1] + 0.7152 * rgb[:, 1:2] + 0.0722 * rgb[:, 2:3]
                sh_w = (np.clip(1.0 - y_cur / 0.68, 0.0, 1.0) ** 1.65) * 0.44
                rgb = np.clip(rgb + shadow * sh_w, 0.0, 1.0)
            if abs(black) > 1e-4:
                y_cur = 0.2126 * rgb[:, 0:1] + 0.7152 * rgb[:, 1:2] + 0.0722 * rgb[:, 2:3]
                blk_w = (np.clip(1.0 - y_cur / 0.42, 0.0, 1.0) ** 2.1) * 0.38
                rgb = np.clip(rgb + black * blk_w, 0.0, 1.0)
            if abs(white) > 1e-4:
                y_cur = 0.2126 * rgb[:, 0:1] + 0.7152 * rgb[:, 1:2] + 0.0722 * rgb[:, 2:3]
                hi_w = (np.clip((y_cur - 0.32) / 0.68, 0.0, 1.0) ** 1.55) * 0.48
                rgb = np.clip(rgb + white * hi_w, 0.0, 1.0)
            if abs(contrast) > 1e-4:
                pivot = 0.435
                c_slope = max(0.65, min(1.45, 1.0 + contrast * 0.65))
                edge_guard = 0.35 + 0.65 * 4.0 * rgb * (1.0 - rgb)
                rgb = np.clip(rgb + edge_guard * (((rgb - pivot) * c_slope + pivot) - rgb), 0.0, 1.0)
            if abs(saturation) > 1e-4:
                sat_gain = max(0.0, min(1.9, 1.0 + saturation * 0.88))
                luma = 0.2126 * rgb[:, 0:1] + 0.7152 * rgb[:, 1:2] + 0.0722 * rgb[:, 2:3]
                rgb = luma + (rgb - luma) * sat_gain

        rgb = np.clip(rgb, 0.0, 1.0)
        lines = [f"LUT_3D_SIZE {size}"]
        lines.extend(f"{row[0]:.5f} {row[1]:.5f} {row[2]:.5f}" for row in rgb)
        out_cube_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_cube_path
    except Exception:
        return None


def render_timeline_to_mp4(
    draft_dir: Path,
    timeline_id: Optional[str],
    output_mp4: Path,
    resolution: str = "1080p",
    progress_cb: Optional[Any] = None,
    loop_enabled: bool = False,
    loop_target_sec: float = 0.0,
    loop_auto_trim: bool = True,
    trim_silence: bool = False,
    sfx_path: str = "",
    sfx_volume: float = 0.15,
    logo_path: str = "",
    logo_corner: str = "top_right",
    logo_scale_pct: float = 0.12,
    logo_opacity: float = 0.90,
    out_meta: Optional[Dict[str, Any]] = None,
) -> Path:
    """
    Kết xuất trực tiếp 1 Timeline trong CapCut Project ra file MP4 hoàn chỉnh (4K hoặc 1080p @ 24fps)
    bằng bộ Render Engine nội bộ của CapCut (`CapCut/Apps/<version>/ffmpeg.exe`),
    chạy ngầm 100% (`CREATE_NO_WINDOW`) không bao giờ hiện hộp thoại CMD làm gián đoạn người dùng.
    """
    ffmpeg_exe = _get_capcut_render_engine_exe()
    draft = load_draft_json(draft_dir, timeline_id=timeline_id)
    fps = int(round(float(draft.get("fps") or 24.0)))
    canvas_cfg = draft.get("canvas_config") or {}
    is_vertical = (
        str(canvas_cfg.get("ratio") or "").strip() == "9:16"
        or (int(canvas_cfg.get("width") or 3840) < int(canvas_cfg.get("height") or 2160))
    )
    is_4k_res = str(resolution).lower() in ("4k", "2160p", "3840x2160")
    if is_vertical:
        target_w, target_h = (2160, 3840) if is_4k_res else (1080, 1920)
    else:
        target_w, target_h = (3840, 2160) if is_4k_res else (1920, 1080)

    materials = draft.get("materials") or {}
    v_mats = {m["id"]: m for m in materials.get("videos", []) if isinstance(m, dict) and "id" in m}
    a_mats = {m["id"]: m for m in materials.get("audios", []) if isinstance(m, dict) and "id" in m}
    fade_mats = {m["id"]: m for m in materials.get("audio_fades", []) if isinstance(m, dict) and "id" in m}
    eff_mats = {m["id"]: m for m in materials.get("effects", []) if isinstance(m, dict) and "id" in m}
    hsl_mats = {m["id"]: m for m in materials.get("hsl", []) if isinstance(m, dict) and "id" in m}

    # Đọc thông số Chỉnh màu tổng thể trên Timeline CapCut 9.x:
    # Lưu ý quan trọng: Trong CapCut Monitor, LumiHub (`effect_id: 7501974767453474064`) đã tích hợp
    # toàn bộ thông số AutoGrade + Preset + LUT vào 10 kênh LumiHub và bảng `materials["hsl"]` của từng segment
    # (với `lut_path = ""`). Do đó KHÔNG áp chồng `td_color["lut_path"]` (LUTTEST10.cube) lần thứ 2 trong FFmpeg;
    # chỉ áp `lut3d` ngoài nếu trên Timeline thực sự có effect `type == "lut"` chứa đường dẫn `.cube`/`.3dl`!
    global_b, global_c, global_s = 0.0, 0.0, 0.0
    adj_lut_path = ""
    td_color = (draft.get("config") or {}).get("thodung_color_grading") or {}
    if isinstance(td_color, dict):
        global_b = float(td_color.get("brightness") or 0.0)
        global_c = float(td_color.get("contrast") or 0.0)
        global_s = float(td_color.get("saturation") or 0.0)

    for eff_m in materials.get("effects", []):
        if not isinstance(eff_m, dict):
            continue
        etype = str(eff_m.get("type") or "")
        if etype == "lut" and (eff_m.get("lut_path") or eff_m.get("path")):
            lp = _resolve_media_path(str(eff_m.get("lut_path") or eff_m.get("path") or ""), draft_dir)
            if lp and os.path.isfile(lp) and lp.lower().endswith((".cube", ".3dl")):
                adj_lut_path = lp

    preset_lut_vf: List[str] = []
    if adj_lut_path and os.path.isfile(adj_lut_path):
        escaped_lut = adj_lut_path.replace("\\", "/").replace(":", "\\:")
        preset_lut_vf.append(f"lut3d=file='{escaped_lut}':interp=tetrahedral")

    v_tracks = [t for t in draft.get("tracks", []) if t.get("type") == "video" and t.get("segments")]
    if not v_tracks:
        raise RuntimeError(f"Timeline '{timeline_id or 'default'}' chưa có cảnh video nào trên Video Track để xuất MP4!")

    v_segs = v_tracks[0].get("segments", [])
    a_tracks = [t for t in draft.get("tracks", []) if t.get("type") == "audio" and t.get("segments")]
    a_segs = a_tracks[0].get("segments", []) if a_tracks else []

    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = WORK_ROOT / f"_render_tmp_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    enc_label, v_codec_args = _detect_capcut_video_encoder(ffmpeg_exe, max(target_w, target_h))
    is_4k_enc = max(target_w, target_h) >= 3840
    denoise_flt = _detect_capcut_denoise_filter(ffmpeg_exe, is_4k_enc)
    fb_bitrate = "80000k" if is_4k_enc else "30000k"
    v_codec_fallback = ["-c:v", "h264_mf", "-b:v", fb_bitrate]
    bt709_vui_args = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
    logo_spec = compute_logo_overlay_spec(
        logo_path=logo_path,
        corner=logo_corner,
        target_w=target_w,
        target_h=target_h,
        scale_pct=logo_scale_pct,
        opacity=logo_opacity,
    )
    if logo_spec:
        print(
            f"    [Logo Overlay] Góc: {logo_spec['corner']} | Rộng: {logo_spec['logo_w']}px | "
            f"Safe Margin tự động: ({logo_spec['margin_x']}px, {logo_spec['margin_y']}px) | Độ mờ: {int(logo_spec['opacity']*100)}%"
        )
    print(f"    [CapCut Render Engine] {target_w}x{target_h} @ {fps}fps | {enc_label} (Chạy ngầm 100%)")

    try:
        import concurrent.futures

        total_segs = len(v_segs)
        missing_paths: List[str] = []
        cube_dedup_cache: Dict[str, Optional[Path]] = {}
        seg_specs: List[Dict[str, Any]] = []
        shadow_dn_count = 0
        draft_cfg = draft.get("config") or {}
        bypass_grade_seg_ids = {
            str(x)
            for x in (
                list(draft_cfg.get("channel_intro_segment_ids") or [])
                + list(draft_cfg.get("channel_logo_segment_ids") or [])
            )
            if x
        }

        for idx, seg in enumerate(v_segs):
            _check_job_control()
            vmat = v_mats.get(seg.get("material_id", ""), {})
            raw_src_path = vmat.get("path") or vmat.get("file_path") or ""
            src_path = _resolve_media_path(raw_src_path, draft_dir)
            if not src_path or not os.path.isfile(src_path):
                if raw_src_path:
                    missing_paths.append(raw_src_path)
                continue
            src_tr = seg.get("source_timerange") or {}
            tgt_tr = seg.get("target_timerange") or {}
            ss_sec = max(0.0, float(src_tr.get("start", 0)) / US_PER_SEC)
            dur_sec = max(0.2, float(tgt_tr.get("duration") or src_tr.get("duration") or 2_000_000) / US_PER_SEC)

            # Kiểm tra scale / zoom nhẹ từ clip_settings & keyframes trên timeline CapCut
            clip_s = (seg.get("clip") or {}).get("scale") or {}
            base_scale = max(1.0, float(clip_s.get("x") or 1.0))
            kfs = seg.get("common_keyframes") or []
            for kf in kfs:
                if kf.get("property_type") == "KFTypeScaleX":
                    vals = [float(p.get("values", [1.0])[0]) for p in (kf.get("keyframe_list") or []) if p.get("values")]
                    if vals:
                        base_scale = max(base_scale, sum(vals) / len(vals))

            scaled_w = int(round(target_w * base_scale))
            scaled_h = int(round(target_h * base_scale))
            if scaled_w % 2 != 0:
                scaled_w += 1
            if scaled_h % 2 != 0:
                scaled_h += 1

            # Bypass toàn bộ thuật toán grading & LUT cho kênh Intro / Logo
            seg_id_str = str(seg.get("id") or "")
            is_grade_bypass = (
                seg_id_str in bypass_grade_seg_ids
                or bool(seg.get("is_channel_intro"))
                or bool(seg.get("is_logo_overlay"))
                or bool(seg.get("bypass_grading"))
                or (seg.get("enable_adjust") is False and seg.get("enable_lut") is False)
            )

            # Đọc thông số AutoGrade LumiHub + HSL riêng của từng phân cảnh (extra_material_refs)
            seg_b, seg_c, seg_s = (0.0, 0.0, 0.0) if is_grade_bypass else (global_b, global_c, global_s)
            seg_temp, seg_tint, seg_white, seg_black, seg_shadow = 0.0, 0.0, 0.0, 0.0, 0.0
            seg_hsl_items: List[Dict[str, Any]] = []
            seg_color_vfs: List[str] = []
            if not is_grade_bypass:
                for ref_id in (seg.get("extra_material_refs") or []):
                    em = eff_mats.get(ref_id)
                    if em:
                        ename = str(em.get("name") or "")
                        etype = str(em.get("type") or "")
                        ev = float(em.get("value") or 0.0)
                        if ename == "brightness_v2" or etype == "brightness":
                            seg_b = ev
                        elif ename == "contrast_v2" or etype == "contrast":
                            seg_c = ev
                        elif ename == "saturation_v2" or etype == "saturation":
                            seg_s = ev
                        elif etype == "temperature":
                            seg_temp = ev
                        elif etype in ("tone", "tint"):
                            seg_tint = ev
                        elif etype in ("white", "highlight"):
                            seg_white = ev
                        elif etype == "black":
                            seg_black = ev
                        elif etype == "shadow":
                            seg_shadow = ev
                    hm = hsl_mats.get(ref_id)
                    if hm:
                        seg_hsl_items.append(hm)

                grade_sig = _make_segment_grade_signature(
                    brightness=seg_b,
                    contrast=seg_c,
                    saturation=seg_s,
                    temperature=seg_temp,
                    tint=seg_tint,
                    white=seg_white,
                    black=seg_black,
                    shadow=seg_shadow,
                    hsl_list=seg_hsl_items,
                    size=33,
                )
                if grade_sig not in cube_dedup_cache:
                    cube_dedup_cache[grade_sig] = _write_segment_grade_cube_lut(
                        tmp_dir / f"grade_u{len(cube_dedup_cache):04d}.cube",
                        brightness=seg_b,
                        contrast=seg_c,
                        saturation=seg_s,
                        temperature=seg_temp,
                        tint=seg_tint,
                        white=seg_white,
                        black=seg_black,
                        shadow=seg_shadow,
                        hsl_list=seg_hsl_items,
                        size=33,
                    )
                seg_cube_p = cube_dedup_cache[grade_sig]

                if seg_cube_p and seg_cube_p.is_file():
                    esc_seg_cube = str(seg_cube_p).replace("\\", "/").replace(":", "\\:")
                    seg_color_vfs.append(f"lut3d=file='{esc_seg_cube}':interp=tetrahedral")
                seg_color_vfs.extend(preset_lut_vf)

            vf_chain, vf_plain, needs_dn = _build_segment_render_vf(
                scaled_w=scaled_w,
                scaled_h=scaled_h,
                target_w=target_w,
                target_h=target_h,
                fps=fps,
                is_4k_enc=is_4k_enc,
                denoise_flt=denoise_flt,
                seg_color_vfs=seg_color_vfs,
                brightness=seg_b,
                shadow=seg_shadow,
                black=seg_black,
            )
            if needs_dn:
                shadow_dn_count += 1

            seg_specs.append({
                "idx": idx,
                "src_path": src_path,
                "ss_sec": ss_sec,
                "dur_sec": dur_sec,
                "vf_chain": vf_chain,
                "vf_plain": vf_plain,
                "seg_out": tmp_dir / f"seg_{idx:04d}.ts",
            })

        enc_lower = enc_label.lower()
        use_parallel_workers = (
            2
            if (
                len(seg_specs) >= 2
                and (
                    "nvenc" in enc_lower
                    or "qsv" in enc_lower
                    or "amf" in enc_lower
                    or (os.cpu_count() or 4) >= 6
                )
            )
            else 1
        )
        if seg_specs:
            print(
                f"    [Adaptive Render] {len(seg_specs)} cảnh | {use_parallel_workers} luồng song song | "
                f"Khử nhiễu vùng tối: {shadow_dn_count}/{len(seg_specs)} cảnh | "
                f"LUT 33³ tái sử dụng: {sum(1 for v in cube_dedup_cache.values() if v is not None)} mẫu"
            )

        parent_job_id = getattr(threading.current_thread(), "job_id", ACTIVE_JOB_ID)
        prog_lock = threading.Lock()
        done_counter = [0]
        last_err_box = [""]
        ordered_results: List[Optional[Tuple[Path, float]]] = [None] * len(seg_specs)

        def _encode_single_segment(slot_idx: int, spec: Dict[str, Any]) -> None:
            threading.current_thread().job_id = parent_job_id  # type: ignore[attr-defined]
            _check_job_control()
            idx_val = int(spec["idx"])
            src_path_val = str(spec["src_path"])
            ss_val = float(spec["ss_sec"])
            dur_val = float(spec["dur_sec"])
            vf_c = str(spec["vf_chain"])
            vf_p = str(spec["vf_plain"])
            seg_out_p: Path = spec["seg_out"]

            def _build_seg_cmd(start_s: float, vf_str: str, codec_a: List[str]) -> List[str]:
                if logo_spec:
                    fc = (
                        f"[0:v]{vf_str}[vbase];"
                        f"[1:v]{logo_spec['logo_vf']}[vlg];"
                        f"[vbase][vlg]overlay={logo_spec['overlay_x']}:{logo_spec['overlay_y']}:format=auto[vout]"
                    )
                    return [
                        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{start_s:.3f}", "-t", f"{dur_val:.3f}",
                        "-i", src_path_val, "-i", logo_spec["logo_path"],
                        "-an", "-filter_complex", fc, "-map", "[vout]",
                        *codec_a, *bt709_vui_args, "-f", "mpegts", str(seg_out_p),
                    ]
                return [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{start_s:.3f}", "-t", f"{dur_val:.3f}",
                    "-i", src_path_val, "-an", "-vf", vf_str,
                    *codec_a, *bt709_vui_args, "-f", "mpegts", str(seg_out_p),
                ]

            cmd1 = _build_seg_cmd(ss_val, vf_c, v_codec_args)
            rc1, _, err1 = _run_managed_subprocess(cmd1)
            if rc1 != 0 or not seg_out_p.exists() or seg_out_p.stat().st_size == 0:
                cmd2 = _build_seg_cmd(0.0, vf_c, v_codec_args)
                rc2, _, err2 = _run_managed_subprocess(cmd2)
                if rc2 != 0 or not seg_out_p.exists() or seg_out_p.stat().st_size == 0:
                    cmd3 = _build_seg_cmd(ss_val, vf_p, v_codec_args)
                    rc3, _, err3 = _run_managed_subprocess(cmd3)
                    if rc3 != 0 or not seg_out_p.exists() or seg_out_p.stat().st_size == 0:
                        cmd4 = _build_seg_cmd(0.0, vf_p, v_codec_fallback)
                        rc4, _, err4 = _run_managed_subprocess(cmd4)
                        if rc4 != 0 or not seg_out_p.exists() or seg_out_p.stat().st_size == 0:
                            err_msg = (err4 or err3 or err2 or err1 or "").strip()
                            with prog_lock:
                                last_err_box[0] = err_msg
                            print(f"    [CẢNH BÁO] Bỏ qua cảnh lỗi #{idx_val + 1} ({Path(src_path_val).name}): {err_msg[:160]}")
                            return

            if seg_out_p.exists() and seg_out_p.stat().st_size > 0:
                ordered_results[slot_idx] = (seg_out_p, dur_val)

            clip_nm = Path(src_path_val).name
            with prog_lock:
                done_counter[0] += 1
                cur_done = done_counter[0]
            if progress_cb:
                progress_cb(cur_done, total_segs, clip_nm)
            if cur_done % 8 == 0 or cur_done == len(seg_specs):
                print(f"    -> Đã kết xuất cảnh {cur_done}/{total_segs} ({clip_nm})")

        if use_parallel_workers <= 1:
            for s_i, sp in enumerate(seg_specs):
                _encode_single_segment(s_i, sp)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=use_parallel_workers) as pool:
                futs = [pool.submit(_encode_single_segment, s_i, sp) for s_i, sp in enumerate(seg_specs)]
                for fut in futs:
                    fut.result()

        seg_files: List[Path] = []
        total_video_dur_sec = 0.0
        for item_res in ordered_results:
            if item_res is not None:
                seg_files.append(item_res[0])
                total_video_dur_sec += item_res[1]
        last_ffmpeg_err = last_err_box[0]

        if not seg_files:
            if last_ffmpeg_err:
                raise RuntimeError(f"Lỗi kết xuất FFmpeg trên Timeline: {last_ffmpeg_err[:220]}")
            if missing_paths:
                sample_missing = Path(missing_paths[0]).name
                raise RuntimeError(
                    f"Không truy cập được {len(missing_paths)}/{total_segs} file video nguồn (VD: {sample_missing}). "
                    f"Hãy kiểm tra kết nối ổ mạng/ổ đĩa chứa Source!"
                )
            raise RuntimeError("Không tìm thấy file video nguồn hợp lệ trên Timeline để xuất MP4!")

        concat_list = tmp_dir / "concat_video.txt"
        concat_list.write_text(
            "\n".join(f"file '{p.as_posix()}'" for p in seg_files),
            encoding="utf-8",
        )

        # Chuẩn bị Audio Track theo đúng phân đoạn trên Timeline CapCut (kèm âm thanh Channel Intro nếu có + Chuẩn hoá -14 LUFS & Audio Fade)
        func_info = draft.get("function_assistant_info") or {}
        norm_loudness_on = bool(func_info.get("normalize_loudness", True))
        trimmed_audios: List[Path] = []

        # Nếu đoạn nhạc đầu tiên bắt đầu sau 0.05s (do có Video Intro của Channel ở đầu `0 .. first_aud_start_sec`),
        # trích xuất âm thanh gốc của Video Intro (hoặc tạo đoạn im lặng AAC khớp thời lượng nếu Intro không có tiếng)
        # để nhạc nền bắt đầu CHÍNH XÁC ngay sau khi Video Intro kết thúc!
        first_aud_start_sec = 0.0
        if a_segs:
            first_aud_start_sec = max(0.0, float((a_segs[0].get("target_timerange") or {}).get("start", 0)) / US_PER_SEC)
        if first_aud_start_sec > 0.05 and v_segs:
            intro_aud_part = tmp_dir / "aud_intro_0000.m4a"
            first_vmat = v_mats.get(v_segs[0].get("material_id", ""), {})
            intro_vpath = _resolve_media_path(str(first_vmat.get("path") or first_vmat.get("file_path") or ""), draft_dir)
            ok_intro_aud = False
            if intro_vpath and os.path.isfile(intro_vpath):
                cmd_ia = [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    "-t", f"{first_aud_start_sec:.3f}",
                    "-i", intro_vpath,
                    "-vn", "-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "256k",
                    str(intro_aud_part),
                ]
                ia_rc, _, _ = _run_managed_subprocess(cmd_ia)
                ok_intro_aud = bool(ia_rc == 0 and intro_aud_part.exists() and intro_aud_part.stat().st_size > 128)
            if not ok_intro_aud:
                cmd_sil = [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-t", f"{first_aud_start_sec:.3f}",
                    "-c:a", "aac", "-b:a", "256k",
                    str(intro_aud_part),
                ]
                sil_rc, _, _ = _run_managed_subprocess(cmd_sil)
                ok_intro_aud = bool(sil_rc == 0 and intro_aud_part.exists() and intro_aud_part.stat().st_size > 0)
            if ok_intro_aud:
                trimmed_audios.append(intro_aud_part)

        audio_track_records: List[Dict[str, Any]] = []
        valid_sfx = str(sfx_path or "").strip()
        use_sfx = bool(valid_sfx and os.path.isfile(valid_sfx) and float(sfx_volume) > 0.005)
        eff_sfx_vol = max(0.0, min(0.45, float(sfx_volume or 0.0)))

        def _probe_aud_dur(fp_chk: Path, fallback_d: float) -> float:
            try:
                import av
                with av.open(str(fp_chk)) as c_av:
                    if c_av.duration:
                        return max(0.1, float(c_av.duration) / 1_000_000.0)
            except Exception:
                pass
            return fallback_d

        for a_idx, a_seg in enumerate(a_segs):
            _check_job_control()
            amat = a_mats.get(a_seg.get("material_id", ""), {})
            raw_ap = amat.get("path") or amat.get("file_path") or ""
            ap = _resolve_media_path(raw_ap, draft_dir)
            if not ap or not os.path.isfile(ap):
                continue
            a_src_tr = a_seg.get("source_timerange") or {}
            a_tgt_tr = a_seg.get("target_timerange") or {}
            a_ss = max(0.0, float(a_src_tr.get("start", 0)) / US_PER_SEC)
            a_dur = float(a_tgt_tr.get("duration") or a_src_tr.get("duration") or 0) / US_PER_SEC
            seg_vol = float(a_seg.get("volume", 1.0))

            # Kiểm tra hiệu ứng Fade-in / Fade-out gắn trên segment
            f_in_s, f_out_s = 0.0, 0.0
            for ref_id in (a_seg.get("extra_material_refs") or []):
                if ref_id in fade_mats:
                    fm = fade_mats[ref_id]
                    f_in_s = float(fm.get("fade_in_duration") or 0) / US_PER_SEC
                    f_out_s = float(fm.get("fade_out_duration") or 0) / US_PER_SEC
                    break

            af_parts: List[str] = []
            if trim_silence and a_dur >= 2.0:
                af_parts.append(
                    "silenceremove=start_periods=1:start_duration=0.15:start_threshold=-45dB,"
                    "areverse,silenceremove=start_periods=1:start_duration=0.15:start_threshold=-45dB,areverse"
                )
            if abs(seg_vol - 1.0) > 1e-3:
                af_parts.append(f"volume={seg_vol:.4f}")
            elif norm_loudness_on and a_dur >= 3.0:
                af_parts.append("loudnorm=I=-14.0:TP=-1.0:LRA=11.0")

            if f_in_s > 0.05:
                af_parts.append(f"afade=t=in:st=0:d={f_in_s:.2f}")
            if f_out_s > 0.05 and a_dur > f_out_s + 0.5:
                af_parts.append(f"afade=t=out:st={max(0.0, a_dur - f_out_s):.2f}:d={f_out_s:.2f}")

            aud_part = tmp_dir / f"aud_{a_idx:04d}.m4a"
            a_cmd = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]
            if a_ss > 0.01:
                a_cmd += ["-ss", f"{a_ss:.3f}"]
            if a_dur > 0.1:
                a_cmd += ["-t", f"{a_dur:.3f}"]
            a_cmd += ["-i", ap, "-vn"]
            if af_parts:
                a_cmd += ["-af", ",".join(af_parts)]
            a_cmd += ["-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "256k", str(aud_part)]
            a_rc, _, _ = _run_managed_subprocess(a_cmd)
            if trim_silence and a_rc == 0 and aud_part.exists() and aud_part.stat().st_size > 0:
                trimmed_d = _probe_aud_dur(aud_part, a_dur)
                if a_dur >= 3.0 and trimmed_d < a_dur * 0.50:
                    # An toàn: không cắt nhầm nhạc ambient quá nhỏ -> chạy lại không silenceremove
                    af_safe = [p_af for p_af in af_parts if "silenceremove" not in p_af]
                    a_cmd_safe = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]
                    if a_ss > 0.01:
                        a_cmd_safe += ["-ss", f"{a_ss:.3f}"]
                    if a_dur > 0.1:
                        a_cmd_safe += ["-t", f"{a_dur:.3f}"]
                    a_cmd_safe += ["-i", ap, "-vn"]
                    if af_safe:
                        a_cmd_safe += ["-af", ",".join(af_safe)]
                    a_cmd_safe += ["-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "256k", str(aud_part)]
                    a_rc, _, _ = _run_managed_subprocess(a_cmd_safe)
            if (a_rc != 0 or not aud_part.exists() or aud_part.stat().st_size == 0) and af_parts:
                # Fallback 1: dùng hệ số volume chuẩn hoá nếu bộ lọc loudnorm gặp file quá ngắn
                a_cmd_fb = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]
                if a_ss > 0.01:
                    a_cmd_fb += ["-ss", f"{a_ss:.3f}"]
                if a_dur > 0.1:
                    a_cmd_fb += ["-t", f"{a_dur:.3f}"]
                a_cmd_fb += ["-i", ap, "-vn", "-af", f"volume={seg_vol:.4f}", "-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "256k", str(aud_part)]
                a_rc, _, _ = _run_managed_subprocess(a_cmd_fb)
                if a_rc != 0 or not aud_part.exists() or aud_part.stat().st_size == 0:
                    # Fallback 2: kết xuất trực tiếp AAC không qua audio filter
                    a_cmd_plain = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]
                    if a_ss > 0.01:
                        a_cmd_plain += ["-ss", f"{a_ss:.3f}"]
                    if a_dur > 0.1:
                        a_cmd_plain += ["-t", f"{a_dur:.3f}"]
                    a_cmd_plain += ["-i", ap, "-vn", "-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "256k", str(aud_part)]
                    a_rc, _, _ = _run_managed_subprocess(a_cmd_plain)
            if a_rc == 0 and aud_part.exists() and aud_part.stat().st_size > 0:
                if use_sfx:
                    sfx_mix_out = tmp_dir / f"aud_sfx_{a_idx:04d}.m4a"
                    mix_cmd = [
                        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                        "-i", str(aud_part), "-stream_loop", "-1", "-i", valid_sfx,
                        "-filter_complex",
                        f"[0:a]volume=1.0[m];[1:a]volume={eff_sfx_vol:.3f}[s];[m][s]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]",
                        "-map", "[aout]", "-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "256k",
                        str(sfx_mix_out),
                    ]
                    m_rc, _, _ = _run_managed_subprocess(mix_cmd)
                    if m_rc == 0 and sfx_mix_out.exists() and sfx_mix_out.stat().st_size > 0:
                        aud_part = sfx_mix_out
                act_dur = _probe_aud_dur(aud_part, a_dur)
                trimmed_audios.append(aud_part)
                audio_track_records.append({
                    "name": Path(ap).name,
                    "duration": round(act_dur, 3),
                    "path": aud_part,
                })

        # --- LOOP TIMELINE 12H + AUTO-TRIM CHỐNG CỤT NHẠC + DISK SMART GUARD ---
        loop_plan: Optional[Dict[str, Any]] = None
        final_video_concat = concat_list
        final_audio_list: List[Path] = list(trimmed_audios)
        final_dur_sec = total_video_dur_sec

        if loop_enabled and float(loop_target_sec) >= 60.0:
            loop_plan = compute_loop_plan(
                base_video_dur=total_video_dur_sec,
                track_durations=[r["duration"] for r in audio_track_records],
                target_sec=min(float(loop_target_sec), MAX_LOOP_DURATION_SEC),
                auto_trim=bool(loop_auto_trim),
            )
            final_dur_sec = float(loop_plan["final_dur"])
            base_bytes = sum(p.stat().st_size for p in rendered_segs if p.exists()) + sum(
                p.stat().st_size for p in trimmed_audios if p.exists()
            )
            ok_disk, disk_msg = check_disk_space_guard(
                output_mp4.parent,
                base_bytes=base_bytes,
                base_dur=max(1.0, total_video_dur_sec),
                final_dur=final_dur_sec,
            )
            print(f"    [Loop 12h] {disk_msg}")
            if not ok_disk:
                raise RuntimeError(disk_msg)

            v_loops = int(loop_plan["video_loops"])
            loop_v_concat = tmp_dir / "concat_video_loop.txt"
            loop_v_lines: List[str] = []
            for _ in range(v_loops):
                for sp_seg in rendered_segs:
                    loop_v_lines.append(f"file '{sp_seg.as_posix()}'")
            loop_v_concat.write_text("\n".join(loop_v_lines), encoding="utf-8")
            final_video_concat = loop_v_concat

            if audio_track_records:
                final_audio_list = []
                for _ in range(int(loop_plan["full_loops"])):
                    final_audio_list.extend([r["path"] for r in audio_track_records])
                p_cnt = int(loop_plan["partial_track_count"])
                if p_cnt > 0:
                    final_audio_list.extend([r["path"] for r in audio_track_records[:p_cnt]])

            trim_note = (
                f" | Auto-Trim: -{loop_plan['auto_trimmed_sec']:.1f}s (không cụt nhạc)"
                if loop_plan.get("auto_trimmed_sec", 0) > 0.5
                else ""
            )
            print(
                f"    [Loop 12h] Nhân bản {loop_plan['full_loops']} vòng + {loop_plan['partial_track_count']} bài cuối "
                f"-> Tổng {final_dur_sec/3600.0:.2f}h ({int(final_dur_sec)}s){trim_note} [Stream-Copy 0% GPU]"
            )

        dur_arg = ["-t", f"{final_dur_sec:.3f}"] if final_dur_sec > 0.5 else ["-shortest"]
        genpts_args = ["-fflags", "+genpts"] if (loop_plan and loop_plan.get("enabled")) else []

        if final_audio_list:
            if len(final_audio_list) == 1:
                final_cmd = [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    *genpts_args,
                    "-f", "concat", "-safe", "0", "-i", str(final_video_concat),
                    "-i", str(final_audio_list[0]),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "copy",
                    *bt709_vui_args,
                    *dur_arg, "-movflags", "+faststart",
                    str(output_mp4),
                ]
            else:
                aud_concat = tmp_dir / "concat_audio.txt"
                aud_concat.write_text(
                    "\n".join(f"file '{p.as_posix()}'" for p in final_audio_list),
                    encoding="utf-8",
                )
                merged_aud = tmp_dir / "merged_audio.m4a"
                ma_rc, _, _ = _run_managed_subprocess(
                    [
                        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0", "-i", str(aud_concat),
                        "-vn", "-c:a", "copy", str(merged_aud),
                    ]
                )
                if ma_rc != 0 or (not merged_aud.exists()) or merged_aud.stat().st_size < 128:
                    # Fallback tái mã hóa AAC 48kHz chuẩn khi ghép nhiều track khác codec (.mp3/.wav) hoặc loop 12h
                    ma_rc2, _, ma_err2 = _run_managed_subprocess(
                        [
                            ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                            "-f", "concat", "-safe", "0", "-i", str(aud_concat),
                            "-vn", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                            str(merged_aud),
                        ]
                    )
                    if ma_rc2 != 0 or (not merged_aud.exists()) or merged_aud.stat().st_size < 128:
                        raise RuntimeError(f"Lỗi ghép audio loop ({len(final_audio_list)} track): {(ma_err2 or '').strip()[:200]}")
                final_cmd = [
                    ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                    *genpts_args,
                    "-f", "concat", "-safe", "0", "-i", str(final_video_concat),
                    "-i", str(merged_aud),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "copy",
                    *bt709_vui_args,
                    *dur_arg, "-movflags", "+faststart",
                    str(output_mp4),
                ]
        else:
            final_cmd = [
                ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
                *genpts_args,
                "-f", "concat", "-safe", "0", "-i", str(final_video_concat),
                "-c:v", "copy", *bt709_vui_args, *dur_arg, "-movflags", "+faststart",
                str(output_mp4),
            ]

        fin_rc, _, fin_err = _run_managed_subprocess(final_cmd)
        if fin_rc != 0:
            raise RuntimeError(f"Lỗi đóng gói file MP4 cuối cùng: {(fin_err or '').strip()[:240]}")

        # Tự động xuất YouTube Chapters (.txt)
        chapters_txt = format_youtube_chapters(audio_track_records, loop_plan=loop_plan)
        chapters_file = write_chapters_file(output_mp4, chapters_txt) if chapters_txt else None
        if chapters_file:
            print(f"    [YouTube Chapters] -> {chapters_file.name} ({len(chapters_txt.splitlines())} mốc bài)")
        if isinstance(out_meta, dict):
            out_meta["chapters_text"] = chapters_txt
            out_meta["chapters_path"] = str(chapters_file) if chapters_file else ""
            out_meta["final_duration_sec"] = round(final_dur_sec, 2)
            out_meta["loop_plan"] = loop_plan
        print(f"    [XUẤT MP4 HOÀN TẤT] -> {output_mp4}")
        return output_mp4
    finally:
        try:
            import shutil as _shutil
            _shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass


def _run_render_queue_worker(body: Dict[str, Any], job_id: Optional[int] = None) -> None:
    """Thực thi Khay Render (Render Queue) tự động xuất Video MP4 hàng loạt cho nhiều Timeline trong CapCut."""
    if job_id is None:
        job_id = ACTIVE_JOB_ID
    threading.current_thread().job_id = job_id  # type: ignore[attr-defined]
    orig_out, orig_err = sys.stdout, sys.stderr
    sys.stdout = _JobLogStream(orig_out)
    sys.stderr = _JobLogStream(orig_err)
    t0 = time.time()

    items: List[Dict[str, Any]] = body.get("items") or []
    output_dir_str = (body.get("output_dir") or "").strip()
    shared_output_name = (body.get("output_filename") or body.get("custom_filename") or "").strip()
    resolution = (body.get("resolution") or "1080p").strip().lower()
    enable_hg_code = bool(body.get("enable_hg_code", False)) and _hg_feature_on()
    base_params: Dict[str, Any] = dict(body.get("base_params") or {})

    loop_enabled = bool(body.get("loop_enabled", False))
    loop_target_sec = min(float(body.get("loop_target_sec") or 0.0), MAX_LOOP_DURATION_SEC)
    loop_auto_trim = bool(body.get("loop_auto_trim", True))
    trim_silence = bool(body.get("trim_silence", False))
    sfx_path = str(body.get("sfx_path") or "").strip()
    sfx_volume = float(body.get("sfx_volume") or 0.15)
    logo_path = str(body.get("logo_path") or "").strip()
    logo_corner = str(body.get("logo_corner") or "top_right").strip()
    logo_scale_pct = float(body.get("logo_scale_pct") or 0.12)
    logo_opacity = float(body.get("logo_opacity") or 0.90)

    out_dir = Path(output_dir_str) if output_dir_str else (WORK_ROOT / "renders")
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        total_items = len(items)
        if total_items == 0:
            raise RuntimeError("Khay Render đang trống! Hãy thêm ít nhất 1 Timeline vào Khay Render.")

        save_recovery_state(WORK_ROOT, "render_queue", body, ["WAITING"] * total_items)

        print("=" * 84)
        print(f"  THỢ DỰNG — KHAY RENDER XUẤT VIDEO MP4 HÀNG LOẠT ({total_items} TIMELINES | {resolution.upper()})")
        print(f"  Thư mục xuất MP4: {out_dir}")
        print("=" * 84)

        completed_outputs: List[Dict[str, Any]] = []
        last_draft_dir: Optional[Path] = None
        last_tl_id: Optional[str] = None

        for idx, item in enumerate(items):
            _check_job_control()
            d_name = item.get("draft_name") or base_params.get("draft_name")
            d_dir = item.get("draft_dir") or base_params.get("draft_dir")
            tl_id = item.get("timeline_id")
            tl_name = item.get("timeline_name") or f"Timeline {idx + 1:02d}"

            with JOB_LOCK:
                if job_id != ACTIVE_JOB_ID:
                    return
                q_state = JOB_STATE.get("queue_items") or []
                if idx < len(q_state):
                    q_state[idx]["status"] = "PROCESSING"
                JOB_STATE["phase"] = f"XUẤT MP4 [{idx + 1}/{total_items}] // {tl_name}"
                JOB_STATE["progress"] = int(round((idx / total_items) * 92)) + 4
                JOB_STATE["status_text"] = f"Đang xuất Video MP4 [{idx + 1}/{total_items}]: {tl_name}..."

            print(f"\n>>> [KHAY RENDER {idx + 1}/{total_items}] Xuất Video MP4 cho Timeline: '{tl_name}'")

            target_draft_p = resolve_draft_dir(draft_dir=d_dir, draft_name=d_name)
            last_draft_dir = target_draft_p
            last_tl_id = tl_id

            out_mp4 = _resolve_unique_mp4_path(
                out_dir=out_dir,
                custom_filename=str(item.get("output_filename") or ""),
                fallback_stem=f"{target_draft_p.name}_{tl_name}",
                item_index=idx,
                total_items=total_items,
                shared_batch_name=shared_output_name,
            )

            def _prog(cur_s: int, tot_s: int, cname: str) -> None:
                with JOB_LOCK:
                    if job_id != ACTIVE_JOB_ID:
                        return
                    base_pct = (idx / total_items) * 92.0
                    sub_pct = (cur_s / max(1, tot_s)) * (92.0 / total_items)
                    JOB_STATE["progress"] = min(98, int(round(base_pct + sub_pct)))
                    JOB_STATE["status_text"] = f"[{idx + 1}/{total_items}] Xuất MP4 '{tl_name}': cảnh {cur_s}/{tot_s} ({cname})"

            update_recovery_item(WORK_ROOT, idx, "PROCESSING")
            render_meta: Dict[str, Any] = {}
            rendered_path = render_timeline_to_mp4(
                target_draft_p,
                timeline_id=tl_id if (tl_id and tl_id != "__NEW__") else None,
                output_mp4=out_mp4,
                resolution=resolution,
                progress_cb=_prog,
                loop_enabled=loop_enabled,
                loop_target_sec=loop_target_sec,
                loop_auto_trim=loop_auto_trim,
                trim_silence=trim_silence,
                sfx_path=sfx_path,
                sfx_volume=sfx_volume,
                logo_path=logo_path,
                logo_corner=logo_corner,
                logo_scale_pct=logo_scale_pct,
                logo_opacity=logo_opacity,
                out_meta=render_meta,
            )
            _check_job_control()
            hged_code = ""
            if enable_hg_code:
                try:
                    from hg_editing_reg import append_hged_to_mp4_path, register_capcut_timeline_hg

                    with JOB_LOCK:
                        if job_id == ACTIVE_JOB_ID:
                            JOB_STATE["status_text"] = f"[{idx + 1}/{total_items}] Đang lấy mã biên tập HGED cho '{tl_name}'..."
                    hg_res = register_capcut_timeline_hg(
                        draft_dir=target_draft_p,
                        timeline_id=tl_id if (tl_id and tl_id != "__NEW__") else None,
                        project_title=rendered_path.stem,
                    )
                    hged_code = str(hg_res.get("resourceFileId") or "").strip()
                    if hged_code:
                        rendered_path = append_hged_to_mp4_path(rendered_path, hged_code)
                        cache_note = " (tái sử dụng mã đã cấp)" if hg_res.get("fromCache") else ""
                        print(f"    [MÃ BIÊN TẬP] '{tl_name}' -> {hged_code}{cache_note}")
                except Exception as hg_exc:
                    print(f"    [CẢNH BÁO] Không lấy được mã biên tập HGED cho '{tl_name}': {hg_exc}")

            mp4_out_str = str(rendered_path)

            with JOB_LOCK:
                if job_id != ACTIVE_JOB_ID:
                    return
                q_state = JOB_STATE.get("queue_items") or []
                if idx < len(q_state):
                    q_state[idx]["status"] = "DONE"
                    q_state[idx]["timeline_id"] = tl_id
                    q_state[idx]["timeline_name"] = tl_name
                    q_state[idx]["output_mp4"] = mp4_out_str
                    q_state[idx]["hg_code"] = hged_code

            update_recovery_item(WORK_ROOT, idx, "DONE")
            completed_outputs.append({
                "timeline_id": tl_id,
                "timeline_name": tl_name,
                "output_mp4": mp4_out_str,
                "hg_code": hged_code,
                "chapters_text": str(render_meta.get("chapters_text") or ""),
                "chapters_path": str(render_meta.get("chapters_path") or ""),
                "status": "DONE",
            })

        clear_recovery_state(WORK_ROOT)
        elapsed = round(time.time() - t0, 2)
        next_seed = random.randint(100, 9999)
        timelines_after = list_project_timelines(last_draft_dir) if last_draft_dir else []
        last_chapters = next((c.get("chapters_text", "") for c in reversed(completed_outputs) if c.get("chapters_text")), "")

        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["phase"] = "HOÀN TẤT XUẤT MP4"
            JOB_STATE["progress"] = 100
            JOB_STATE["elapsed_sec"] = elapsed
            JOB_STATE["status_text"] = f"Đã xuất xong {total_items} Video MP4 trong {elapsed}s!"
            JOB_STATE["result"] = {
                "next_seed": next_seed,
                "queue_completed": completed_outputs,
                "output_dir": str(out_dir),
                "timeline_id": last_tl_id,
                "timelines": timelines_after,
                "chapters_text": last_chapters,
            }
    except JobCancelledError as c_exc:
        print(f"\n[ĐÃ DỪNG KHAY RENDER]: {c_exc}")
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            for q_it in (JOB_STATE.get("queue_items") or []):
                if q_it.get("status") in ("PROCESSING", "WAITING"):
                    q_it["status"] = "STOPPED"
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["progress"] = 0
            JOB_STATE["phase"] = "ĐÃ DỪNG KHAY RENDER"
            JOB_STATE["error"] = None
            JOB_STATE["status_text"] = "⏹ Đã chấm dứt tác vụ Khay Render."
    except Exception as exc:
        tb = traceback.format_exc()
        print(f"\n[LỖI KHAY RENDER]: {exc}\n{tb}")
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["phase"] = "LỖI KHAY RENDER"
            JOB_STATE["error"] = str(exc)
            JOB_STATE["status_text"] = f"Lỗi Khay Render: {exc}"
    finally:
        _kill_active_subproc()
        sys.stdout = orig_out
        sys.stderr = orig_err


def _run_edit_queue_worker(body: Dict[str, Any], job_id: Optional[int] = None) -> None:
    """
    Thực thi KHAY EDIT (Batch Edit Queue):
      - Cho phép mỗi mục trong khay giữ cấu hình riêng biệt (Source Folders, Audio, Thứ tự Audio, Style, Timeline đích).
      - Hỗ trợ 2 chế độ:
        1. `edit_only`       : Dựng hàng loạt tất cả các Timeline đã cấu hình trong Khay Edit vào Project CapCut.
        2. `edit_and_render` : Dựng hàng loạt từng Timeline trong Khay Edit VÀ kết xuất ra Video MP4 bằng CapCut Engine.
    """
    if job_id is None:
        job_id = ACTIVE_JOB_ID
    threading.current_thread().job_id = job_id  # type: ignore[attr-defined]
    orig_out, orig_err = sys.stdout, sys.stderr
    sys.stdout = _JobLogStream(orig_out)
    sys.stderr = _JobLogStream(orig_err)
    t0 = time.time()

    items: List[Dict[str, Any]] = body.get("items") or []
    edit_queue_mode = (body.get("edit_queue_mode") or "edit_only").strip().lower()
    do_render_after_edit = edit_queue_mode in ("edit_and_render", "auto_edit_and_render")
    output_dir_str = (body.get("output_dir") or "").strip()
    resolution = (body.get("resolution") or "1080p").strip().lower()
    enable_hg_code = bool(body.get("enable_hg_code", False)) and _hg_feature_on()
    base_params: Dict[str, Any] = dict(body.get("base_params") or {})

    out_dir = Path(output_dir_str) if output_dir_str else (WORK_ROOT / "renders")
    if do_render_after_edit:
        out_dir.mkdir(parents=True, exist_ok=True)

    try:
        total_items = len(items)
        if total_items == 0:
            raise RuntimeError("Khay Edit đang trống! Hãy chọn Source, Audio, Timeline và nhấn '+ VÀO KHAY EDIT'.")

        mode_label = "EDIT + RENDER MP4 HÀNG LOẠT" if do_render_after_edit else "EDIT HÀNG LOẠT TRONG PROJECT"
        print("=" * 84)
        print(f"  THỢ DỰNG — BẮT ĐẦU KHAY EDIT ({total_items} TIMELINES | {mode_label})")
        if do_render_after_edit:
            print(f"  Thư mục xuất MP4 ({resolution.upper()}): {out_dir}")
        print("=" * 84)

        completed_outputs: List[Dict[str, Any]] = []
        used_seeds = set()
        last_draft_dir: Optional[Path] = None
        last_tl_id: Optional[str] = None
        last_plan_summary: Optional[Dict[str, Any]] = None

        for idx, item in enumerate(items):
            _check_job_control()
            # Gộp base_params và cấu hình riêng đã lưu trong từng mục Khay Edit
            job_p = dict(base_params)
            if isinstance(item.get("job_payload"), dict):
                job_p.update(item["job_payload"])
            for k in (
                "workflow_mode", "draft_name", "draft_dir", "timeline_id", "create_new_timeline",
                "new_timeline_name", "style", "cross_dissolve", "dissolve_duration", "auto_zoom",
                "zoom_easing", "aspect_ratio", "auto_grade", "color_preset", "lut_path", "lut_intensity",
                "normalize_audio", "audio_fade", "audio_fade_in", "audio_fade_out",
                "group_by_location", "auto_reload", "auto_minimize", "reset_draft",
                "intro_source_a", "source_a_folders", "add_channel_intro", "channel_intro_video",
                "trim_ratio", "handle_in",
                "handle_out", "avoid_repeat", "fixed_bpm", "selected_bins", "selected_audio_paths",
                "audio_order_mode", "random_audio", "source_dirs", "audio_files", "shotlist_path",
            ):
                if k in item and item[k] is not None:
                    job_p[k] = item[k]

            d_name = job_p.get("draft_name")
            d_dir = job_p.get("draft_dir")
            target_draft_p = resolve_draft_dir(draft_dir=d_dir, draft_name=d_name)
            last_draft_dir = target_draft_p
            job_p["draft_dir"] = str(target_draft_p)
            job_p["draft_name"] = target_draft_p.name

            tl_id = item.get("timeline_id") or job_p.get("timeline_id")
            is_new_tl = bool(item.get("create_new_timeline") or job_p.get("create_new_timeline") or tl_id == "__NEW__")
            tl_name = (
                item.get("timeline_name")
                or job_p.get("new_timeline_name")
                or f"Dòng thời gian {idx + 1:02d}"
            )
            item_style = (job_p.get("style") or DEFAULT_STYLE).lower()

            if is_new_tl:
                job_p["create_new_timeline"] = True
                job_p["timeline_id"] = None
                job_p["new_timeline_name"] = tl_name
            else:
                job_p["create_new_timeline"] = False
                job_p["timeline_id"] = tl_id

            # Giữ nguyên tuyệt đối Seed gốc khi người dùng bấm 'SỬA' cấu hình mục trong Khay Edit (`preserve_seed=True`),
            # hoặc đảm bảo mỗi mục mới có Seed riêng không trùng lặp.
            raw_seed_val = item.get("seed")
            if raw_seed_val is not None and bool(item.get("preserve_seed")):
                item_seed = int(raw_seed_val)
                job_p["preserve_seed"] = True
            else:
                item_seed = int(raw_seed_val or random.randint(100, 9999))
                while item_seed in used_seeds:
                    item_seed = random.randint(100, 9999)
                job_p["preserve_seed"] = False
            used_seeds.add(item_seed)
            job_p["seed"] = item_seed

            with JOB_LOCK:
                if job_id != ACTIVE_JOB_ID:
                    return
                eq_state = JOB_STATE.get("edit_queue_items") or []
                if idx < len(eq_state):
                    eq_state[idx]["status"] = "EDITING"
                JOB_STATE["phase"] = f"KHAY EDIT [{idx + 1}/{total_items}] // DỰNG '{tl_name}'"
                JOB_STATE["progress"] = int(round((idx / total_items) * 90)) + 4
                JOB_STATE["status_text"] = f"Đang dựng [{idx + 1}/{total_items}]: {tl_name} ({item_style.upper()})..."

            bins_desc = ", ".join(job_p.get("selected_bins") or []) or (
                f"{len(job_p.get('source_dirs') or [])} Folder PC" if job_p.get("source_dirs") else "Tất cả Folder"
            )
            aud_cnt = len(job_p.get("selected_audio_paths") or job_p.get("audio_files") or [])
            print(
                f"\n>>> [KHAY EDIT {idx + 1}/{total_items}] Timeline: '{tl_name}' "
                f"({'TẠO MỚI' if is_new_tl else 'CẬP NHẬT'}) | Style: {item_style.upper()} "
                f"| Source: [{bins_desc}] | Nhạc: {aud_cnt} bài | Seed: {item_seed}"
            )

            should_auto_reload = bool(job_p.get("auto_reload", True))
            plan, rep, _ = _execute_edit_job(
                job_p,
                auto_reload_override=should_auto_reload,
            )
            tl_id = rep.get("timeline_id") or tl_id
            tl_name = rep.get("timeline_name") or tl_name
            last_tl_id = tl_id

            cuts_list = plan.get("cuts", [])
            last_plan_summary = {
                "style": plan.get("style"),
                "fps": plan.get("timeline_fps", 24.0),
                "total_duration_sec": round(float(plan.get("total_duration_sec", 0)), 2),
                "total_frames": plan.get("total_frames", 0),
                "cuts_count": len(cuts_list),
                "transitions_count": rep.get("transitions_inserted", 0),
                "zoom_cuts_count": rep.get("static_cuts", 0),
            }

            mp4_out_str = ""
            if do_render_after_edit:
                _check_job_control()
                print(
                    f">>> [AUTO-RELOAD -> RENDER {idx + 1}/{total_items}] Timeline '{tl_name}' đã được cập nhật & reload vào CapCut. "
                    f"Tiếp tục kết xuất Video MP4 ({resolution.upper()})..."
                )
                with JOB_LOCK:
                    if job_id != ACTIVE_JOB_ID:
                        return
                    eq_state = JOB_STATE.get("edit_queue_items") or []
                    if idx < len(eq_state):
                        eq_state[idx]["status"] = "RENDERING"
                        eq_state[idx]["timeline_id"] = tl_id
                        eq_state[idx]["timeline_name"] = tl_name
                    JOB_STATE["phase"] = f"KHAY EDIT [{idx + 1}/{total_items}] // XUẤT MP4 '{tl_name}'"
                    JOB_STATE["status_text"] = f"Đã reload Timeline '{tl_name}' -> Đang xuất MP4 [{idx + 1}/{total_items}]..."

                shared_eq_name = (body.get("output_filename") or body.get("custom_filename") or "").strip()
                out_mp4 = _resolve_unique_mp4_path(
                    out_dir=out_dir,
                    custom_filename=str(item.get("output_filename") or ""),
                    fallback_stem=f"{target_draft_p.name}_{tl_name}_{item_style}",
                    item_index=idx,
                    total_items=total_items,
                    shared_batch_name=shared_eq_name,
                )

                def _prog_eq(cur_s: int, tot_s: int, cname: str) -> None:
                    with JOB_LOCK:
                        if job_id != ACTIVE_JOB_ID:
                            return
                        base_pct = ((idx + 0.45) / total_items) * 90.0
                        sub_pct = (cur_s / max(1, tot_s)) * (45.0 / total_items)
                        JOB_STATE["progress"] = min(98, int(round(base_pct + sub_pct)))
                        JOB_STATE["status_text"] = f"[{idx + 1}/{total_items}] Xuất MP4 '{tl_name}': cảnh {cur_s}/{tot_s} ({cname})"

                eq_loop_enabled = bool(body.get("loop_enabled", False))
                eq_loop_target_sec = min(float(body.get("loop_target_sec") or 0.0), MAX_LOOP_DURATION_SEC)
                eq_loop_auto_trim = bool(body.get("loop_auto_trim", True))
                eq_trim_silence = bool(body.get("trim_silence", True))
                eq_sfx_path = str(body.get("sfx_path") or "").strip()
                eq_sfx_volume = float(body.get("sfx_volume") or 0.15)
                eq_logo_path = str(body.get("logo_path") or "").strip()
                eq_logo_corner = str(body.get("logo_corner") or "top_right").strip()
                eq_logo_scale = float(body.get("logo_scale_pct") or 0.12)
                eq_logo_opacity = float(body.get("logo_opacity") or 0.90)

                rendered_path = render_timeline_to_mp4(
                    target_draft_p,
                    timeline_id=tl_id,
                    output_mp4=out_mp4,
                    resolution=resolution,
                    progress_cb=_prog_eq,
                    loop_enabled=eq_loop_enabled,
                    loop_target_sec=eq_loop_target_sec,
                    loop_auto_trim=eq_loop_auto_trim,
                    trim_silence=eq_trim_silence,
                    sfx_path=eq_sfx_path,
                    sfx_volume=eq_sfx_volume,
                    logo_path=eq_logo_path,
                    logo_corner=eq_logo_corner,
                    logo_scale_pct=eq_logo_scale,
                    logo_opacity=eq_logo_opacity,
                )
                _check_job_control()
                hged_code = ""
                if enable_hg_code:
                    try:
                        from hg_editing_reg import append_hged_to_mp4_path, register_capcut_timeline_hg

                        with JOB_LOCK:
                            if job_id == ACTIVE_JOB_ID:
                                JOB_STATE["status_text"] = f"[{idx + 1}/{total_items}] Đang lấy mã biên tập HGED cho '{tl_name}'..."
                        hg_res = register_capcut_timeline_hg(
                            draft_dir=target_draft_p,
                            timeline_id=tl_id,
                            project_title=rendered_path.stem,
                        )
                        hged_code = str(hg_res.get("resourceFileId") or "").strip()
                        if hged_code:
                            rendered_path = append_hged_to_mp4_path(rendered_path, hged_code)
                            cache_note = " (tái sử dụng mã đã cấp)" if hg_res.get("fromCache") else ""
                            print(f"    [MÃ BIÊN TẬP] '{tl_name}' -> {hged_code}{cache_note}")
                    except Exception as hg_exc:
                        print(f"    [CẢNH BÁO] Không lấy được mã biên tập HGED cho '{tl_name}': {hg_exc}")
                mp4_out_str = str(rendered_path)
            else:
                _check_job_control()
                hged_code = ""
                if enable_hg_code:
                    try:
                        from hg_editing_reg import register_capcut_timeline_hg

                        custom_proj_t = str(item.get("output_filename") or f"{target_draft_p.name}_{tl_name}").strip()
                        with JOB_LOCK:
                            if job_id == ACTIVE_JOB_ID:
                                JOB_STATE["status_text"] = f"[{idx + 1}/{total_items}] Đang lấy mã biên tập HGED cho '{tl_name}'..."
                        hg_res = register_capcut_timeline_hg(
                            draft_dir=target_draft_p,
                            timeline_id=tl_id,
                            project_title=custom_proj_t,
                        )
                        hged_code = str(hg_res.get("resourceFileId") or "").strip()
                        if hged_code:
                            cache_note = " (giữ nguyên mã đã cấp)" if hg_res.get("fromCache") else ""
                            print(f"    [MÃ BIÊN TẬP] '{tl_name}' -> {hged_code}{cache_note}")
                    except Exception as hg_exc:
                        print(f"    [CẢNH BÁO] Không lấy được mã biên tập HGED cho '{tl_name}': {hg_exc}")

            with JOB_LOCK:
                if job_id != ACTIVE_JOB_ID:
                    return
                eq_state = JOB_STATE.get("edit_queue_items") or []
                if idx < len(eq_state):
                    eq_state[idx]["status"] = "DONE"
                    eq_state[idx]["timeline_id"] = tl_id
                    eq_state[idx]["timeline_name"] = tl_name
                    eq_state[idx]["cuts_count"] = len(cuts_list)
                    eq_state[idx]["output_mp4"] = mp4_out_str
                    eq_state[idx]["hg_code"] = hged_code
                    eq_state[idx]["seed"] = item_seed

            completed_outputs.append({
                "timeline_id": tl_id,
                "timeline_name": tl_name,
                "style": item_style,
                "seed": item_seed,
                "cuts_count": len(cuts_list),
                "output_mp4": mp4_out_str,
                "hg_code": hged_code,
                "status": "DONE",
            })

        elapsed = round(time.time() - t0, 2)
        next_seed = random.randint(100, 9999)
        timelines_after = list_project_timelines(last_draft_dir) if last_draft_dir else []

        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["phase"] = "HOÀN TẤT KHAY EDIT"
            JOB_STATE["progress"] = 100
            JOB_STATE["elapsed_sec"] = elapsed
            JOB_STATE["status_text"] = (
                f"Đã Dựng + Xuất MP4 xong {total_items} Timelines trong {elapsed}s!"
                if do_render_after_edit
                else f"Đã Dựng xong {total_items} Timelines trong Khay Edit ({elapsed}s)!"
            )
            JOB_STATE["result"] = {
                "next_seed": next_seed,
                "edit_queue_completed": completed_outputs,
                "output_dir": str(out_dir) if do_render_after_edit else "",
                "timeline_id": last_tl_id,
                "timelines": timelines_after,
                "plan_summary": last_plan_summary,
            }
    except JobCancelledError as c_exc:
        print(f"\n[ĐÃ DỪNG KHAY EDIT]: {c_exc}")
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            for eq_it in (JOB_STATE.get("edit_queue_items") or []):
                if eq_it.get("status") in ("EDITING", "RENDERING", "WAITING"):
                    eq_it["status"] = "STOPPED"
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["progress"] = 0
            JOB_STATE["phase"] = "ĐÃ DỪNG KHAY EDIT"
            JOB_STATE["error"] = None
            JOB_STATE["status_text"] = "⏹ Đã chấm dứt tác vụ Khay Edit."
    except Exception as exc:
        tb = traceback.format_exc()
        print(f"\n[LỖI KHAY EDIT]: {exc}\n{tb}")
        with JOB_LOCK:
            if job_id != ACTIVE_JOB_ID:
                return
            JOB_STATE["running"] = False
            JOB_STATE["paused"] = False
            JOB_STATE["phase"] = "LỖI KHAY EDIT"
            JOB_STATE["error"] = str(exc)
            JOB_STATE["status_text"] = f"Lỗi Khay Edit: {exc}"
    finally:
        _kill_active_subproc()
        sys.stdout = orig_out
        sys.stderr = orig_err


class ThoDungRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def do_GET(self) -> None:
        global LAST_PING_TIME
        LAST_PING_TIME = time.time()
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route in ("/", "/index.html"):
            if UI_HTML_PATH.exists():
                raw = UI_HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            else:
                self._send_json({"error": "Không tìm thấy file giao diện ui/thodung.html"}, status=404)
            return

        if route == "/favicon.ico":
            if ICON_PATH.exists():
                raw = ICON_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/x-icon")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.send_response(204)
                self.end_headers()
            return

        if route == "/manifest.json":
            manifest_data = {
                "name": "Thợ Dựng — CapCut",
                "short_name": "Thợ Dựng",
                "description": "Thợ Dựng — Auto-Edit System for CapCut",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#05080c",
                "theme_color": "#05080c",
                "icons": [
                    {
                        "src": "/favicon.ico",
                        "sizes": "256x256 128x128 64x64 48x48 32x32 16x16",
                        "type": "image/x-icon",
                    }
                ],
            }
            self._send_json(manifest_data)
            return

        if route == "/api/ping":
            self._send_json({"ok": True, "edition": "capcut", "version": "3.5", "ts": LAST_PING_TIME})
            return

        if route == "/api/drafts":
            drafts = get_all_drafts_summary()
            roots = [str(r) for r in default_capcut_drafts_roots()]
            latest_plan = None
            for cand_plan in (
                WORK_ROOT / "cut_list.json",
                APP_DIR.parent / "output_1105_relax" / "cut_list.json",
            ):
                if cand_plan.exists():
                    try:
                        p_json = json.loads(cand_plan.read_text(encoding="utf-8"))
                        latest_plan = {
                            "cuts": p_json.get("cuts", []),
                            "total_duration_sec": p_json.get("total_duration_sec", 0),
                            "style": p_json.get("style", ""),
                        }
                        break
                    except Exception:
                        pass
            self._send_json({"drafts": drafts, "drafts_roots": roots, "latest_plan": latest_plan})
            return

        if route == "/api/inspect_draft":
            qs = urllib.parse.parse_qs(parsed.query)
            ddir = (qs.get("draft_dir") or [""])[0]
            dname = (qs.get("draft_name") or qs.get("draft") or [""])[0]
            tl_id = (qs.get("timeline_id") or [""])[0] or None
            try:
                p = resolve_draft_dir(draft_dir=ddir or None, draft_name=dname or None)
                self._send_json({"ok": True, "draft": inspect_single_draft(p, include_cuts=True, timeline_id=tl_id)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/sfx/list":
            try:
                import auto_sfx as _asfx
                _s_root = APP_ROOT.parent if APP_ROOT.name == "client_engine" else APP_ROOT
                lib_dir = _asfx.get_default_sfx_library_dir(_s_root)
                manifest = _asfx.ensure_sfx_library_structure(lib_dir)
                clip_st = _asfx._GLOBAL_CLIP_CLS.get_status()
                self._send_json({
                    "ok": True,
                    "lib_dir": str(lib_dir),
                    "categories": _asfx.SFX_CATEGORIES,
                    "items": manifest.get("items", []),
                    "clip_status": clip_st,
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if route == "/api/sfx/audio":
            try:
                import auto_sfx as _asfx
                qs = urllib.parse.parse_qs(parsed.query)
                sid = (qs.get("id") or [""])[0]
                _s_root = APP_ROOT.parent if APP_ROOT.name == "client_engine" else APP_ROOT
                lib_dir = _asfx.get_default_sfx_library_dir(_s_root)
                manifest = _asfx.ensure_sfx_library_structure(lib_dir)
                hit = next((it for it in manifest.get("items", []) if it.get("id") == sid), None)
                if not hit:
                    self._send_json({"ok": False, "error": "Not found"}, status=404)
                    return
                fp = lib_dir / hit["rel_path"]
                if not fp.is_file():
                    self._send_json({"ok": False, "error": "File missing"}, status=404)
                    return
                raw = fp.read_bytes()
                ext = fp.suffix.lower()
                ctype = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".flac": "audio/flac"}.get(ext, "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if route == "/api/job_status":
            with JOB_LOCK:
                if JOB_STATE["running"] and JOB_STATE["started_at"] > 0:
                    JOB_STATE["elapsed_sec"] = round(time.time() - JOB_STATE["started_at"], 1)
                snapshot = json.loads(json.dumps(JOB_STATE))
            self._send_json(snapshot)
            return

        if route == "/api/sfx_library":
            self._send_json({"ok": True, "items": load_sfx_library(WORK_ROOT, app_dir=APP_DIR)})
            return

        if route == "/api/recovery_state":
            with JOB_LOCK:
                is_running = bool(JOB_STATE.get("running"))
            rec = None if is_running else load_recovery_state(WORK_ROOT)
            self._send_json({"ok": True, "has_recovery": bool(rec), "recovery": rec})
            return

        if route == "/api/hg_config":
            try:
                from hg_editing_reg import load_hg_config
                cfg = load_hg_config()
                self._send_json({
                    "ok": True,
                    "env": cfg.get("env", "staging"),
                    "is_production": bool(cfg.get("is_production")),
                    "user_id": cfg.get("user_id", ""),
                    "active_user_id": cfg.get("active_user_id", ""),
                    "active_api_base": cfg.get("active_api_base", ""),
                    "has_api_key": bool(cfg.get("active_api_key")),
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        self._send_json({"error": f"Route not found: {route}"}, status=404)

    def do_POST(self) -> None:
        global LAST_PING_TIME, JOB_PAUSED, JOB_CANCEL_REQUESTED, ACTIVE_JOB_ID
        LAST_PING_TIME = time.time()
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        body = self._read_json_body()

        if route == "/api/job_pause":
            with JOB_LOCK:
                if not JOB_STATE.get("running"):
                    self._send_json({"ok": False, "error": "Hiện không có tiến trình nào đang chạy để tạm dừng."}, status=400)
                    return
                req_pause = body.get("paused")
                new_paused = (not JOB_PAUSED) if req_pause is None else bool(req_pause)
                JOB_PAUSED = new_paused
                JOB_STATE["paused"] = new_paused
                if new_paused:
                    prev_phase = str(JOB_STATE.get("phase") or "")
                    if not prev_phase.startswith("⏸ TẠM DỪNG"):
                        JOB_STATE["_prev_phase"] = prev_phase
                        JOB_STATE["phase"] = f"⏸ TẠM DỪNG // {prev_phase}"
                    JOB_STATE["status_text"] = "⏸ Tiến trình đang tạm dừng. Nhấn TIẾP TỤC để chạy tiếp..."
                    JOB_STATE["logs"].append("[TẠM DỪNG] Đã tạm dừng tiến trình theo yêu cầu người dùng.")
                else:
                    prev_phase = JOB_STATE.pop("_prev_phase", None)
                    if prev_phase:
                        JOB_STATE["phase"] = prev_phase
                    elif str(JOB_STATE.get("phase") or "").startswith("⏸ TẠM DỪNG // "):
                        JOB_STATE["phase"] = str(JOB_STATE["phase"]).replace("⏸ TẠM DỪNG // ", "", 1)
                    JOB_STATE["status_text"] = "▶ Đã tiếp tục tiến trình..."
                    JOB_STATE["logs"].append("[TIẾP TỤC] Đã tiếp tục chạy tiến trình.")
            with SUBPROC_LOCK:
                procs_snap = list(ACTIVE_SUBPROCS)
                if ACTIVE_SUBPROC is not None and ACTIVE_SUBPROC not in procs_snap:
                    procs_snap.append(ACTIVE_SUBPROC)
                for p_sub in procs_snap:
                    if p_sub is not None and p_sub.poll() is None:
                        _suspend_or_resume_pid(p_sub.pid, new_paused)
            self._send_json({"ok": True, "paused": new_paused})
            return

        if route == "/api/job_stop":
            _kill_active_subproc()
            with JOB_LOCK:
                ACTIVE_JOB_ID += 1
                JOB_CANCEL_REQUESTED = True
                JOB_PAUSED = False
                JOB_STATE["running"] = False
                JOB_STATE["paused"] = False
                JOB_STATE["progress"] = 0
                JOB_STATE["phase"] = "ĐÃ DỪNG TÁC VỤ"
                JOB_STATE["error"] = None
                JOB_STATE["status_text"] = "⏹ Đã chấm dứt tác vụ ngay lập tức."
                for q_it in (JOB_STATE.get("queue_items") or []):
                    if q_it.get("status") in ("PROCESSING", "WAITING"):
                        q_it["status"] = "STOPPED"
                for eq_it in (JOB_STATE.get("edit_queue_items") or []):
                    if eq_it.get("status") in ("EDITING", "RENDERING", "WAITING"):
                        eq_it["status"] = "STOPPED"
                JOB_STATE["logs"].append("[STOP] Đã chấm dứt tác vụ ngay lập tức.")
                if len(JOB_STATE["logs"]) > 15:
                    JOB_STATE["logs"] = JOB_STATE["logs"][-15:]
            self._send_json({"ok": True, "stopped": True, "running": False, "progress": 0})
            return

        if route == "/api/refresh_timeline":
            dname = (body.get("draft_name") or body.get("draft") or "").strip() or None
            ddir = (body.get("draft_dir") or "").strip() or None
            tl_id = (body.get("timeline_id") or "").strip() or None
            sync_capcut = bool(body.get("sync_capcut", False))
            try:
                drafts = get_all_drafts_summary()
                open_draft = next((d for d in drafts if d.get("is_open_in_capcut")), None)
                if sync_capcut and open_draft:
                    target_p = Path(open_draft["draft_dir"])
                elif ddir or dname:
                    target_p = resolve_draft_dir(draft_dir=ddir, draft_name=dname)
                else:
                    target_p = Path(drafts[0]["draft_dir"]) if drafts else resolve_draft_dir()
                flushed = False
                if sync_capcut and (target_p / ".locked").exists():
                    flushed = flush_capcut_live_timeline(target_p)
                    drafts = get_all_drafts_summary()
                draft_detail = inspect_single_draft(target_p, include_cuts=True, timeline_id=tl_id)
                self._send_json({
                    "ok": True,
                    "flushed_capcut": flushed,
                    "drafts": drafts,
                    "draft": draft_detail,
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/create_timeline":
            dname = (body.get("draft_name") or body.get("draft") or "").strip() or None
            ddir = (body.get("draft_dir") or "").strip() or None
            new_name = (body.get("timeline_name") or "").strip() or None
            copy_from = (body.get("copy_from_timeline_id") or "").strip() or None
            try:
                target_p = resolve_draft_dir(draft_dir=ddir, draft_name=dname)
                created = create_new_timeline_in_project(
                    target_p,
                    new_name=new_name,
                    copy_from_timeline_id=copy_from,
                )
                draft_detail = inspect_single_draft(target_p, include_cuts=True, timeline_id=created["id"])
                self._send_json({
                    "ok": True,
                    "created_timeline": created,
                    "draft": draft_detail,
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/select_timeline":
            dname = (body.get("draft_name") or body.get("draft") or "").strip() or None
            ddir = (body.get("draft_dir") or "").strip() or None
            tl_id = (body.get("timeline_id") or "").strip() or None
            custom_name = (body.get("timeline_name") or "").strip() or None
            try:
                target_p = resolve_draft_dir(draft_dir=ddir, draft_name=dname)
                if tl_id and tl_id != "__NEW__":
                    set_active_project_timeline(target_p, tl_id, custom_name=custom_name)
                draft_detail = inspect_single_draft(
                    target_p,
                    include_cuts=True,
                    timeline_id=None if tl_id == "__NEW__" else tl_id,
                )
                self._send_json({
                    "ok": True,
                    "draft": draft_detail,
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.15), os._exit(0)), daemon=True).start()
            return

        if route == "/api/sfx/add":
            try:
                import auto_sfx as _asfx
                cat = str(body.get("category") or "waterfall").strip()
                files = body.get("files") or native_browse_audio_files()
                if not files:
                    self._send_json({"ok": True, "added": [], "cancelled": True})
                    return
                _s_root = APP_ROOT.parent if APP_ROOT.name == "client_engine" else APP_ROOT
                lib_dir = _asfx.get_default_sfx_library_dir(_s_root)
                res = _asfx.add_sfx_files_to_library(lib_dir, cat, files)
                self._send_json({"ok": True, "added": res["added"], "skipped": res["skipped"], "items": res["manifest"].get("items", [])})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/sfx/update":
            try:
                import auto_sfx as _asfx
                sid = str(body.get("id") or "")
                _s_root = APP_ROOT.parent if APP_ROOT.name == "client_engine" else APP_ROOT
                lib_dir = _asfx.get_default_sfx_library_dir(_s_root)
                manifest = _asfx.update_sfx_item(lib_dir, sid, body)
                self._send_json({"ok": True, "items": manifest.get("items", [])})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/sfx/delete":
            try:
                import auto_sfx as _asfx
                sid = str(body.get("id") or "")
                _s_root = APP_ROOT.parent if APP_ROOT.name == "client_engine" else APP_ROOT
                lib_dir = _asfx.get_default_sfx_library_dir(_s_root)
                manifest = _asfx.remove_sfx_item(lib_dir, sid, delete_file=True)
                self._send_json({"ok": True, "items": manifest.get("items", [])})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/sfx/open_folder":
            try:
                import auto_sfx as _asfx
                _s_root = APP_ROOT.parent if APP_ROOT.name == "client_engine" else APP_ROOT
                lib_dir = _asfx.get_default_sfx_library_dir(_s_root)
                _asfx.ensure_sfx_library_structure(lib_dir)
                if os.name == "nt":
                    os.startfile(str(lib_dir))
                self._send_json({"ok": True, "folder": str(lib_dir)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/sfx/browse_model":
            try:
                import auto_sfx as _asfx
                folder = native_browse_folder("Chọn thư mục chứa model CLIP ONNX (.onnx + text_emb.npz)")
                if not folder:
                    self._send_json({"ok": True, "cancelled": True})
                    return
                dst = _asfx.get_shared_clip_model_dir()
                dst.mkdir(parents=True, exist_ok=True)
                copied = 0
                for fp in Path(folder).iterdir():
                    if fp.is_file() and (fp.suffix.lower() in (".onnx", ".npz")):
                        shutil.copy2(fp, dst / fp.name)
                        copied += 1
                _asfx._GLOBAL_CLIP_CLS._checked = False
                st = _asfx._GLOBAL_CLIP_CLS.get_status()
                self._send_json({"ok": True, "copied": copied, "clip_status": st})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/open_logs":
            try:
                import app_logger as _al
                ld = _al.get_logs_dir(APP_ROOT)
                ld.mkdir(parents=True, exist_ok=True)
                if os.name == "nt":
                    os.startfile(str(ld))
                self._send_json({"ok": True, "folder": str(ld)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/open_folder":
            folder_str = (body.get("folder") or "").strip()
            target_f = Path(folder_str) if folder_str else (WORK_ROOT / "renders")
            target_f.mkdir(parents=True, exist_ok=True)
            try:
                if os.name == "nt":
                    os.startfile(str(target_f))
                self._send_json({"ok": True, "folder": str(target_f)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/browse_folder":
            folder = native_browse_folder(body.get("title") or "Chọn thư mục chứa Video Source 4K")
            self._send_json({"ok": bool(folder), "folder": folder})
            return

        if route == "/api/browse_audio":
            files = native_browse_audio_files()
            self._send_json({"ok": bool(files), "files": files, "audio_files": files})
            return

        if route == "/api/browse_lut":
            lut_file = native_browse_lut_file()
            self._send_json({"ok": bool(lut_file), "lut_path": lut_file or "", "lut_name": Path(lut_file).name if lut_file else ""})
            return

        if route == "/api/browse_shotlist":
            sl_file = native_browse_shotlist_file()
            self._send_json({"ok": bool(sl_file), "shotlist_path": sl_file or "", "shotlist_name": Path(sl_file).name if sl_file else ""})
            return

        if route == "/api/browse_logo":
            lg_file = native_browse_logo_file()
            self._send_json({"ok": bool(lg_file), "logo_path": lg_file or "", "logo_name": Path(lg_file).name if lg_file else ""})
            return

        if route == "/api/sfx_import":
            picked = native_browse_sfx_files()
            items_sfx = import_sfx_files(WORK_ROOT, picked, app_dir=APP_DIR) if picked else load_sfx_library(WORK_ROOT, app_dir=APP_DIR)
            self._send_json({"ok": bool(picked), "added": len(picked), "items": items_sfx})
            return

        if route == "/api/sfx_remove":
            tpath = str(body.get("path") or "").strip()
            items_sfx = remove_sfx_file(WORK_ROOT, tpath, app_dir=APP_DIR)
            self._send_json({"ok": True, "items": items_sfx})
            return

        if route == "/api/submit_feedback":
            with JOB_LOCK:
                logs_snap = list(JOB_STATE.get("logs") or [])
            res_fb = submit_feedback_to_sheet(
                work_root=WORK_ROOT,
                app_dir=APP_DIR,
                category=str(body.get("category") or "bug"),
                message=str(body.get("message") or ""),
                logs=logs_snap,
            )
            self._send_json(res_fb, status=200 if res_fb.get("ok") else 400)
            return

        if route == "/api/recovery_dismiss":
            clear_recovery_state(WORK_ROOT)
            self._send_json({"ok": True})
            return

        if route == "/api/recovery_resume":
            rec = load_recovery_state(WORK_ROOT)
            if not rec:
                self._send_json({"ok": False, "error": "Không có hàng đợi dở dang để phục hồi."}, status=400)
                return
            orig_body = dict(rec.get("body") or {})
            orig_items = list(orig_body.get("items") or [])
            statuses = list(rec.get("statuses") or [])
            rem_items = [it for i, it in enumerate(orig_items) if i >= len(statuses) or statuses[i] not in ("DONE", "SKIPPED")]
            if not rem_items:
                clear_recovery_state(WORK_ROOT)
                self._send_json({"ok": False, "error": "Tất cả mục trong hàng đợi đã hoàn tất."}, status=400)
                return
            orig_body["items"] = rem_items
            with JOB_LOCK:
                if JOB_STATE["running"]:
                    self._send_json({"ok": False, "error": "Đang có tiến trình khác đang chạy!"}, status=409)
                    return
                ACTIVE_JOB_ID += 1
                my_job_id = ACTIVE_JOB_ID
                JOB_CANCEL_REQUESTED = False
                JOB_PAUSED = False
                JOB_STATE.update({
                    "running": True,
                    "paused": False,
                    "phase": "PHỤC HỒI HÀNG ĐỢI...",
                    "progress": 5,
                    "status_text": f"Đang chạy tiếp {len(rem_items)} tác vụ dở dang...",
                    "logs": [f"[PHỤC HỒI] Tiếp tục {len(rem_items)} tác vụ chưa hoàn tất."],
                    "error": None,
                    "result": None,
                    "started_at": time.time(),
                    "elapsed_sec": 0.0,
                    "queue_items": [
                        {"timeline_id": it.get("timeline_id"), "timeline_name": it.get("timeline_name") or f"TL {i+1}", "status": "WAITING"}
                        for i, it in enumerate(rem_items)
                    ],
                })
            t_rec = threading.Thread(target=_run_render_queue_worker, args=(orig_body, my_job_id), daemon=True)
            t_rec.start()
            self._send_json({"ok": True, "resumed": len(rem_items)})
            return

        if route == "/api/browse_video":
            vid_file = native_browse_video_file(body.get("title") or "Chọn Video Intro của Channel (.mp4, .mov, .mkv...)")
            dur_s = 0.0
            if vid_file and os.path.isfile(vid_file):
                try:
                    import av
                    cont_v = av.open(vid_file)
                    if cont_v.duration:
                        dur_s = round(float(cont_v.duration) / 1_000_000.0, 2)
                    cont_v.close()
                except Exception:
                    dur_s = 0.0
            self._send_json({
                "ok": bool(vid_file),
                "video_path": vid_file or "",
                "video_name": Path(vid_file).name if vid_file else "",
                "duration_sec": dur_s,
            })
            return

        if route == "/api/scan_local":
            sdirs = body.get("source_dirs") or []
            afiles = body.get("audio_files") or []
            dname = (body.get("draft_name") or "").strip() or None
            ddir = (body.get("draft_dir") or "").strip() or None
            info = scan_local_sources(sdirs, afiles, include_catalog=True)
            scanned_cat = info.pop("_catalog", None)
            imported_to_project = False
            if sdirs or afiles:
                try:
                    target_p = resolve_draft_dir(draft_dir=ddir, draft_name=dname)
                    import_sources_to_project_bin(
                        target_dir=target_p,
                        source_dirs=sdirs if sdirs else None,
                        audio_files=afiles if afiles else None,
                        catalog=scanned_cat,
                    )
                    imported_to_project = True
                except Exception:
                    pass
            self._send_json({"ok": True, "imported_to_project": imported_to_project, **info})
            return

        if route == "/api/run_edit":
            _kill_active_subproc()
            with JOB_LOCK:
                ACTIVE_JOB_ID += 1
                my_job_id = ACTIVE_JOB_ID
                JOB_PAUSED = False
                JOB_CANCEL_REQUESTED = False
                JOB_STATE["running"] = True
                JOB_STATE["paused"] = False
                JOB_STATE["phase"] = "KHỞI ĐỘNG THỢ DỰNG..."
                JOB_STATE["progress"] = 5
                JOB_STATE["status_text"] = "Đang đọc dữ liệu nguồn & timeline..."
                JOB_STATE["logs"] = []
                JOB_STATE["error"] = None
                JOB_STATE["result"] = None
                JOB_STATE["started_at"] = time.time()
                JOB_STATE["elapsed_sec"] = 0.0

            t = threading.Thread(target=_run_edit_worker, args=(body, my_job_id), daemon=True)
            t.start()
            self._send_json({"ok": True, "message": "Đã bắt đầu quy trình dựng phim!"})
            return

        if route == "/api/hg_config":
            try:
                from hg_editing_reg import save_hg_config
                cfg = save_hg_config(body)
                self._send_json({
                    "ok": True,
                    "env": cfg.get("env", "staging"),
                    "is_production": bool(cfg.get("is_production")),
                    "user_id": cfg.get("user_id", ""),
                    "active_user_id": cfg.get("active_user_id", ""),
                    "active_api_base": cfg.get("active_api_base", ""),
                    "has_api_key": bool(cfg.get("active_api_key")),
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/register_hg_code":
            if not _hg_feature_on():
                self._send_json({
                    "ok": False,
                    "disabled": True,
                    "error": "Chức năng lấy Mã Biên Tập (HGED) đang tạm vô hiệu hoá trên phiên bản này.",
                })
                return
            try:
                from hg_editing_reg import register_capcut_timeline_hg
                dname = (body.get("draft_name") or "").strip() or None
                ddir = (body.get("draft_dir") or "").strip() or None
                tl_id = (body.get("timeline_id") or "").strip() or None
                proj_title = (body.get("project_title") or "").strip()
                force_new = bool(body.get("force_new", False))
                target_p = resolve_draft_dir(draft_dir=ddir, draft_name=dname)
                res_hg = register_capcut_timeline_hg(
                    draft_dir=target_p,
                    timeline_id=None if tl_id == "__NEW__" else tl_id,
                    project_title=proj_title or f"{target_p.name}_{tl_id or 'Main'}",
                    force_new=force_new,
                )
                self._send_json(res_hg)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if route == "/api/run_render_queue":
            items = body.get("items") or []
            if not items:
                self._send_json({"ok": False, "error": "Khay Render đang trống! Hãy thêm ít nhất 1 Timeline vào Khay Render."}, status=400)
                return
            _kill_active_subproc()
            with JOB_LOCK:
                ACTIVE_JOB_ID += 1
                my_job_id = ACTIVE_JOB_ID
                JOB_PAUSED = False
                JOB_CANCEL_REQUESTED = False
                JOB_STATE["running"] = True
                JOB_STATE["paused"] = False
                JOB_STATE["phase"] = f"KHỞI ĐỘNG KHAY RENDER ({len(items)} TIMELINES)..."
                JOB_STATE["progress"] = 3
                JOB_STATE["status_text"] = f"Chuẩn bị chạy tự động {len(items)} Timelines trong Khay Render..."
                JOB_STATE["logs"] = []
                JOB_STATE["error"] = None
                JOB_STATE["result"] = None
                JOB_STATE["started_at"] = time.time()
                JOB_STATE["elapsed_sec"] = 0.0
                JOB_STATE["queue_items"] = [
                    {
                        "index": i,
                        "timeline_id": it.get("timeline_id"),
                        "timeline_name": it.get("timeline_name") or f"Timeline {i + 1:02d}",
                        "style": it.get("style") or "chill",
                        "action": it.get("action") or body.get("queue_mode") or "auto_edit_and_render",
                        "status": "WAITING",
                        "output_mp4": "",
                        "hg_code": str(it.get("hg_code") or ""),
                    }
                    for i, it in enumerate(items)
                ]

            t = threading.Thread(target=_run_render_queue_worker, args=(body, my_job_id), daemon=True)
            t.start()
            self._send_json({"ok": True, "message": f"Đã bắt đầu chạy Khay Render ({len(items)} Timelines)!"})
            return

        if route == "/api/run_edit_queue":
            items = body.get("items") or []
            if not items:
                self._send_json({"ok": False, "error": "Khay Edit đang trống! Hãy thêm ít nhất 1 cấu hình Timeline vào Khay Edit."}, status=400)
                return
            _kill_active_subproc()
            with JOB_LOCK:
                ACTIVE_JOB_ID += 1
                my_job_id = ACTIVE_JOB_ID
                JOB_PAUSED = False
                JOB_CANCEL_REQUESTED = False
                JOB_STATE["running"] = True
                JOB_STATE["paused"] = False
                JOB_STATE["phase"] = f"KHỞI ĐỘNG KHAY EDIT ({len(items)} TIMELINES)..."
                JOB_STATE["progress"] = 3
                JOB_STATE["status_text"] = f"Chuẩn bị dựng tự động {len(items)} Timelines trong Khay Edit..."
                JOB_STATE["logs"] = []
                JOB_STATE["error"] = None
                JOB_STATE["result"] = None
                JOB_STATE["started_at"] = time.time()
                JOB_STATE["elapsed_sec"] = 0.0
                JOB_STATE["edit_queue_items"] = [
                    {
                        "index": i,
                        "timeline_id": it.get("timeline_id"),
                        "timeline_name": it.get("timeline_name") or f"Dòng thời gian {i + 1:02d}",
                        "style": it.get("style") or "chill",
                        "status": "WAITING",
                        "cuts_count": 0,
                        "output_mp4": "",
                        "hg_code": str(it.get("hg_code") or ""),
                    }
                    for i, it in enumerate(items)
                ]

            t = threading.Thread(target=_run_edit_queue_worker, args=(body, my_job_id), daemon=True)
            t.start()
            self._send_json({"ok": True, "message": f"Đã bắt đầu chạy Khay Edit ({len(items)} Timelines)!"})
            return

        self._send_json({"error": f"POST route not found: {route}"}, status=404)


def _find_free_port(preferred: int = 18935) -> int:
    for p in (preferred, 18936, 18937, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", p))
                return int(s.getsockname()[1])
        except Exception:
            continue
    return preferred


THODUNG_AUMID = "ThoDung.CapCut.Studio"


def _resolve_thodung_icon_and_exe() -> Tuple[str, str]:
    ico_candidates = [
        ICON_PATH,
        APP_DIR / "thodung_icon.ico",
        APP_DIR.parent / "Tho_Dung_Standalone" / "thodung_icon.ico",
        APP_DIR.parent / "Tho_Dung_Standalone" / "ui" / "thodung_icon.ico",
    ]
    ico_str = str(ICON_PATH)
    for c in ico_candidates:
        if c.exists():
            ico_str = str(c.resolve())
            break

    exe_candidates = [
        APP_DIR / "ThoDung.exe",
        APP_DIR.parent / "Tho_Dung_Standalone" / "ThoDung.exe",
    ]
    exe_str = sys.executable
    for e in exe_candidates:
        if e.exists():
            exe_str = str(e.resolve())
            break
    return ico_str, exe_str


def _set_window_aumid_and_icon_win32(hwnd: int, ico_path: str, exe_path: str, app_title: str = "Thợ Dựng") -> None:
    """
    Gán trực tiếp biểu tượng `thodung_icon.ico`, tiêu đề `Thợ Dựng`, và bộ thuộc tính Windows Shell Taskbar
    (`PKEY_AppUserModel_ID`, `PKEY_AppUserModel_RelaunchDisplayNameResource`, `PKEY_AppUserModel_RelaunchIconResource`,
    `PKEY_AppUserModel_RelaunchCommand`) lên cửa sổ `hwnd` để thanh Taskbar Windows hiển thị đúng icon và tên
    'Thợ Dựng' thay vì Microsoft Edge.
    """
    if os.name != "nt" or not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes as wt

        u32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32

        # 1. Đổi tiêu đề cửa sổ và gắn HICON lớn/nhỏ cho cả Window lẫn Window Class
        u32.SetWindowTextW(wt.HWND(hwnd), app_title)
        if ico_path and os.path.isfile(ico_path):
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            h_icon_big = u32.LoadImageW(0, ico_path, IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
            h_icon_sm = u32.LoadImageW(0, ico_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            if h_icon_big:
                u32.SendMessageW(wt.HWND(hwnd), WM_SETICON, 1, h_icon_big)
                try:
                    u32.SetClassLongPtrW(wt.HWND(hwnd), -14, h_icon_big)  # GCLP_HICON
                except Exception:
                    pass
            if h_icon_sm:
                u32.SendMessageW(wt.HWND(hwnd), WM_SETICON, 0, h_icon_sm)
                try:
                    u32.SetClassLongPtrW(wt.HWND(hwnd), -34, h_icon_sm)  # GCLP_HICONSM
                except Exception:
                    pass

        # 2. Gán IPropertyStore trên HWND qua SHGetPropertyStoreForWindow
        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class PROPERTYKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]

        class PROPVARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", ctypes.c_ushort),
                ("wReserved1", ctypes.c_ushort),
                ("wReserved2", ctypes.c_ushort),
                ("wReserved3", ctypes.c_ushort),
                ("pwszVal", ctypes.c_wchar_p),
                ("padding", ctypes.c_ulonglong),
            ]

        # IID_IPropertyStore = {886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}
        iid_prop_store = GUID(
            0x886D8EEB,
            0x8CF2,
            0x4446,
            (ctypes.c_ubyte * 8)(0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99),
        )
        # System.AppUserModel fmtid = {9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}
        fmtid_aum = GUID(
            0x9F4C2855,
            0x9F79,
            0x4B39,
            (ctypes.c_ubyte * 8)(0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3),
        )

        pkey_relaunch_cmd = PROPERTYKEY(fmtid_aum, 2)
        pkey_relaunch_icon = PROPERTYKEY(fmtid_aum, 3)
        pkey_relaunch_name = PROPERTYKEY(fmtid_aum, 4)
        pkey_aumid = PROPERTYKEY(fmtid_aum, 5)

        prop_store = ctypes.c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(
            wt.HWND(hwnd),
            ctypes.byref(iid_prop_store),
            ctypes.byref(prop_store),
        )
        if hr == 0 and prop_store.value:
            # IPropertyStore vtable: 0=QueryInterface, 1=AddRef, 2=Release, 3=GetCount, 4=GetAt, 5=GetValue, 6=SetValue, 7=Commit
            vtable = ctypes.cast(
                ctypes.cast(prop_store, ctypes.POINTER(ctypes.c_void_p))[0],
                ctypes.POINTER(ctypes.c_void_p),
            )
            SetValueProto = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.POINTER(PROPERTYKEY),
                ctypes.POINTER(PROPVARIANT),
            )
            CommitProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
            ReleaseProto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

            set_val_fn = SetValueProto(vtable[6])
            commit_fn = CommitProto(vtable[7])
            release_fn = ReleaseProto(vtable[2])

            def _set_str_prop(pkey: PROPERTYKEY, val: str) -> None:
                pv = PROPVARIANT()
                pv.vt = 31  # VT_LPWSTR
                pv.pwszVal = val
                set_val_fn(prop_store, ctypes.byref(pkey), ctypes.byref(pv))

            _set_str_prop(pkey_aumid, THODUNG_AUMID)
            _set_str_prop(pkey_relaunch_name, app_title)
            if ico_path:
                _set_str_prop(pkey_relaunch_icon, f"{ico_path},0")
            if exe_path:
                _set_str_prop(pkey_relaunch_cmd, f'"{exe_path}"')
            commit_fn(prop_store)
            release_fn(prop_store)
    except Exception:
        pass


def _ensure_start_menu_shortcut(ico_path: str, exe_path: str) -> None:
    """
    Đảm bảo shortcut `Thợ Dựng.lnk` trong Start Menu Programs có gắn `AppUserModelID = ThoDung.AutoEdit.Studio`
    và `IconLocation = thodung_icon.ico` để Windows Taskbar hiển thị đúng tên 'Thợ Dựng' và biểu tượng riêng.
    """
    if os.name != "nt":
        return
    try:
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            return
        programs_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not programs_dir.exists():
            return
        lnk_path = programs_dir / "Thợ Dựng — CapCut.lnk"
        ps_script = f"""
$ErrorActionPreference = 'SilentlyContinue'
$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut('{str(lnk_path).replace("'", "''")}')
$Shortcut.TargetPath = '{exe_path.replace("'", "''")}'
$Shortcut.WorkingDirectory = '{str( Path(exe_path).parent ).replace("'", "''")}'
$Shortcut.IconLocation = '{ico_path.replace("'", "''")},0'
$Shortcut.Description = 'Thợ Dựng — CapCut'
$Shortcut.Save()
"""
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            timeout=5,
            creationflags=NO_WINDOW_FLAG,
        )
        if lnk_path.exists():
            import ctypes

            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            ole32.CoInitialize(None)

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_ulong),
                    ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            class PROPERTYKEY(ctypes.Structure):
                _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]

            class PROPVARIANT(ctypes.Structure):
                _fields_ = [
                    ("vt", ctypes.c_ushort),
                    ("wReserved1", ctypes.c_ushort),
                    ("wReserved2", ctypes.c_ushort),
                    ("wReserved3", ctypes.c_ushort),
                    ("pwszVal", ctypes.c_wchar_p),
                    ("padding", ctypes.c_ulonglong),
                ]

            iid_prop_store = GUID(
                0x886D8EEB, 0x8CF2, 0x4446,
                (ctypes.c_ubyte * 8)(0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99),
            )
            fmtid_aum = GUID(
                0x9F4C2855, 0x9F79, 0x4B39,
                (ctypes.c_ubyte * 8)(0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3),
            )
            pkey_aumid = PROPERTYKEY(fmtid_aum, 5)
            pkey_relaunch_name = PROPERTYKEY(fmtid_aum, 4)
            pkey_relaunch_icon = PROPERTYKEY(fmtid_aum, 3)

            prop_store = ctypes.c_void_p()
            # GPS_READWRITE = 0x2
            hr = shell32.SHGetPropertyStoreFromParsingName(
                ctypes.c_wchar_p(str(lnk_path)),
                None,
                2,
                ctypes.byref(iid_prop_store),
                ctypes.byref(prop_store),
            )
            if hr == 0 and prop_store.value:
                vtable = ctypes.cast(
                    ctypes.cast(prop_store, ctypes.POINTER(ctypes.c_void_p))[0],
                    ctypes.POINTER(ctypes.c_void_p),
                )
                SetValueProto = ctypes.WINFUNCTYPE(
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(PROPERTYKEY),
                    ctypes.POINTER(PROPVARIANT),
                )
                CommitProto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
                ReleaseProto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
                set_val_fn = SetValueProto(vtable[6])
                commit_fn = CommitProto(vtable[7])
                release_fn = ReleaseProto(vtable[2])

                for pk, val in (
                    (pkey_aumid, THODUNG_AUMID),
                    (pkey_relaunch_name, "Thợ Dựng — CapCut"),
                    (pkey_relaunch_icon, f"{ico_path},0"),
                ):
                    pv = PROPVARIANT()
                    pv.vt = 31
                    pv.pwszVal = val
                    set_val_fn(prop_store, ctypes.byref(pk), ctypes.byref(pv))
                commit_fn(prop_store)
                release_fn(prop_store)
    except Exception:
        pass


def _start_window_branding_watcher() -> None:
    """Luồng ngầm tự động nhận diện cửa sổ ứng dụng Thợ Dựng và gắn Icon + Tên Taskbar chuẩn."""
    if os.name != "nt":
        return

    def _worker() -> None:
        ico_path, exe_path = _resolve_thodung_icon_and_exe()
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(THODUNG_AUMID)
        except Exception:
            pass
        _ensure_start_menu_shortcut(ico_path, exe_path)

        import ctypes
        from ctypes import wintypes as wt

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
                title = (buf.value or "").strip()
                t_low = title.lower()
                if "resolve" in t_low or "18945" in t_low:
                    return True
                if (
                    ("thợ dựng" in t_low and "capcut" in t_low)
                    or ("tho dung" in t_low and "capcut" in t_low)
                    or "127.0.0.1:18935" in t_low
                ):
                    cls_buf = ctypes.create_unicode_buffer(128)
                    u32.GetClassNameW(hwnd, cls_buf, 128)
                    if "chrome_widgetwin" in (cls_buf.value or "").lower():
                        if hwnd not in styled_hwnds or "edge" in t_low or "127.0.0.1" in t_low:
                            _set_window_aumid_and_icon_win32(int(hwnd), ico_path, exe_path, "Thợ Dựng — CapCut")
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


def launch_app_window(url: str) -> Optional[subprocess.Popen]:
    """Khởi chạy cửa sổ ứng dụng độc lập Thợ Dựng (16:9) với biểu tượng và tên Taskbar riêng."""
    _start_window_branding_watcher()
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    profile_dir = APP_DIR / ".thodung_capcut_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        default_dir = profile_dir / "Default"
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
        if exe.exists():
            cmd = [
                str(exe),
                f"--app={url}",
                f"--window-size={win_w},{win_h}",
                f"--window-position={win_x},{win_y}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--disable-translate",
                "--disable-features=Translate,TranslateUI,EdgeTranslate,msTranslate",
            ]
            try:
                return subprocess.Popen(cmd)
            except Exception:
                continue

    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass
    return None


def main() -> None:
    try:
        import app_logger as _al
        _al.init_app_logging(APP_ROOT, app_tag="ThoDungCapCutCloud", version="0.2.7")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="THỢ DỰNG — Hệ thống Auto-Edit CapCut")
    ap.add_argument("--port", type=int, default=18935, help="Cổng chạy server cục bộ (mặc định 18935)")
    ap.add_argument("--no-browser", action="store_true", help="Chỉ chạy server mà không tự mở cửa sổ App")
    ap.add_argument("--auto-shutdown", action=argparse.BooleanOptionalAction, default=True,
                    help="Tự động đóng tiến trình ngầm khi người dùng tắt cửa sổ ứng dụng")
    args = ap.parse_args()

    target_port = args.port if args.port > 0 else 18935
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{target_port}/api/ping", timeout=0.8) as resp:
            if resp.status == 200:
                # Luôn tắt tiến trình server cũ để nạp code mới nhất và quyền thực thi đầy đủ
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{target_port}/api/shutdown", data=b"{}", method="POST")
                    urllib.request.urlopen(req, timeout=0.5)
                except Exception:
                    pass
                if os.name == "nt":
                    try:
                        net_out = subprocess.check_output(["netstat", "-ano"], text=True, errors="replace")
                        for ln in net_out.splitlines():
                            if f":{target_port} " in ln and "LISTENING" in ln:
                                old_pid = ln.strip().split()[-1]
                                if old_pid.isdigit() and int(old_pid) != os.getpid():
                                    subprocess.run(["taskkill", "/F", "/PID", old_pid], capture_output=True)
                    except Exception:
                        pass
                time.sleep(0.45)
    except Exception:
        pass

    # Tự động dọn dẹp .auto_edit_staged cũ và chuẩn hoá ID bên trong Timelines/<tid>/draft_content.json
    try:
        for d_info in list_capcut_drafts():
            d_path = Path(d_info["draft_dir"])
            shutil.rmtree(d_path / ".auto_edit_staged", ignore_errors=True)
            tl_root = d_path / "Timelines"
            if tl_root.is_dir():
                for sub in tl_root.iterdir():
                    if sub.is_dir() and (sub / "draft_content.json").is_file():
                        try:
                            dc = json.loads((sub / "draft_content.json").read_text(encoding="utf-8", errors="replace"))
                            if str(dc.get("id") or "") != sub.name:
                                dc["id"] = sub.name
                                s_dc = json.dumps(dc, ensure_ascii=False)
                                for fn in ("draft_content.json", "draft_content.json.bak", "draft_info.json", "template.tmp", "template-2.tmp"):
                                    if (sub / fn).exists():
                                        (sub / fn).write_text(s_dc, encoding="utf-8")
                        except Exception:
                            pass
            if not (d_path / ".locked").exists():
                ensure_project_timelines_structure(d_path, write_disk=True)
    except Exception:
        pass

    port = _find_free_port(target_port)
    server = ThreadingHTTPServer(("127.0.0.1", port), ThoDungRequestHandler)
    url = f"http://127.0.0.1:{port}/"
    print(f"[THỢ DỰNG] Server đang chạy tại: {url}", flush=True)

    proc = None
    if not args.no_browser:
        proc = launch_app_window(url)

    def _watchdog() -> None:
        time.sleep(30.0)
        while True:
            time.sleep(5.0)
            with JOB_LOCK:
                is_busy = JOB_STATE["running"]
            if is_busy:
                continue
            if proc is not None and proc.poll() is not None and (time.time() - LAST_PING_TIME) > 30.0:
                os._exit(0)

    if args.auto_shutdown and not args.no_browser:
        threading.Thread(target=_watchdog, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
