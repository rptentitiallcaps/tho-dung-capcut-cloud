#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
capcut_context.py — Đọc Draft của CapCut PC (Audio Track + Kho Source) -> capcut_context.json
=============================================================================================
Tương đương `resolve_context.py` bên DaVinci Resolve:
  1. Tự tìm thư mục Drafts của CapCut PC trên Windows/macOS hoặc nhận `--draft-dir` / `--draft-name`.
  2. Đọc `draft_content.json` (hoặc `draft_info.json`) của project CapCut.
  3. Trích xuất toàn bộ clip nhạc đã đặt trên Audio Track (đường dẫn file, offset nguồn, vị trí timeline).
  4. Quét kho video source từ thư mục ổ cứng (`--source-dir`, tự nhận diện thư mục con theo địa danh)
     hoặc tái sử dụng danh sách clip từ JSON (`--media-pool-json`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from plan_cuts import load_source_catalog

US_PER_SEC = 1_000_000.0
DEFAULT_FPS = 24.0


def _safe_exists(p: Optional[Path]) -> bool:
    if not p:
        return False
    try:
        return p.exists()
    except OSError:
        return False


def _safe_is_file(p: Optional[Path]) -> bool:
    if not p:
        return False
    try:
        return p.exists() and p.is_file()
    except OSError:
        return False


def _safe_is_dir(p: Optional[Path]) -> bool:
    if not p:
        return False
    try:
        return p.exists() and p.is_dir()
    except OSError:
        return False


def _safe_mtime(p: Optional[Path]) -> float:
    if not p:
        return 0.0
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _safe_ctime(p: Optional[Path]) -> float:
    if not p:
        return 0.0
    try:
        return p.stat().st_ctime
    except OSError:
        return 0.0


def default_capcut_drafts_roots() -> List[Path]:
    """Các đường dẫn mặc định chứa project (Drafts) của CapCut PC / JianyingPro."""
    roots: List[Path] = []
    local_app = os.environ.get("LOCALAPPDATA", "")
    user_home = Path.home()
    candidates = [
        Path(local_app) / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft" if local_app else None,
        Path(local_app) / "JianyingPro" / "User Data" / "Projects" / "com.lveditor.draft" if local_app else None,
        user_home / "AppData" / "Local" / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft",
        user_home / "Movies" / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft",
    ]
    for c in candidates:
        if c and c.exists() and c not in roots:
            roots.append(c)
    return roots


def list_capcut_drafts(drafts_root: Optional[str] = None) -> List[Dict]:
    """Liệt kê các Draft hiện có trong thư mục CapCut."""
    roots = [Path(drafts_root)] if drafts_root else default_capcut_drafts_roots()
    out: List[Dict] = []
    for r in roots:
        if not _safe_exists(r):
            continue
        try:
            items = list(r.iterdir())
        except OSError:
            continue
        for sub in sorted(items, key=_safe_mtime, reverse=True):
            if not _safe_is_dir(sub) or sub.name.startswith("."):
                continue
            content_file = _find_draft_json(sub)
            if content_file:
                out.append({
                    "name": sub.name,
                    "draft_dir": str(sub.resolve()),
                    "content_json": str(content_file.resolve()),
                    "mtime": _safe_mtime(sub),
                })
    return out


def _find_draft_json(draft_dir: Path, timeline_id: Optional[str] = None) -> Optional[Path]:
    """
    Tìm file JSON chứa nội dung Timeline của CapCut.
    Nếu truyền `timeline_id` (UUID hoặc tên timeline), ưu tiên đọc đúng `Timelines/<timeline_id>/draft_content.json`.
    Từ CapCut 8.x/9.x trở đi, dữ liệu timeline thực tế nằm trong `Timelines/<uuid>/draft_content.json`
    kèm theo `draft_content.json` ở thư mục gốc.
    """
    draft_dir = Path(draft_dir)
    tl_root = draft_dir / "Timelines"
    if timeline_id and timeline_id not in ("default", "main", "__NEW__") and _safe_exists(tl_root):
        direct_c = tl_root / timeline_id / "draft_content.json"
        if _safe_is_file(direct_c):
            return direct_c
        # Cho phép truyền tên timeline thay vì UUID
        for tl_info in list_project_timelines(draft_dir):
            if tl_info.get("name", "").strip().lower() == timeline_id.strip().lower() or tl_info.get("id") == timeline_id:
                cand_p = Path(tl_info.get("content_path") or "")
                if _safe_is_file(cand_p):
                    return cand_p

    candidates: List[Path] = []
    if _safe_is_dir(tl_root):
        proj_json = tl_root / "project.json"
        if _safe_is_file(proj_json):
            try:
                p_data = json.loads(proj_json.read_text(encoding="utf-8"))
                main_id = p_data.get("main_timeline_id")
                if main_id:
                    tl_c = tl_root / main_id / "draft_content.json"
                    if _safe_is_file(tl_c):
                        return tl_c
            except Exception:
                pass
        layout_json = draft_dir / "timeline_layout.json"
        if _safe_is_file(layout_json):
            try:
                l_data = json.loads(layout_json.read_text(encoding="utf-8", errors="replace"))
                for dock in l_data.get("dockItems", []):
                    for tid in dock.get("timelineIds", []):
                        tl_c = tl_root / str(tid) / "draft_content.json"
                        if _safe_is_file(tl_c) and tl_c not in candidates:
                            candidates.append(tl_c)
            except Exception:
                pass
        try:
            for sub in tl_root.iterdir():
                if _safe_is_dir(sub):
                    tl_c = sub / "draft_content.json"
                    if _safe_is_file(tl_c) and tl_c not in candidates:
                        candidates.append(tl_c)
        except Exception:
            pass
    for fname in ("draft_content.json", "draft_info.json"):
        p = draft_dir / fname
        if _safe_is_file(p):
            candidates.append(p)
    if not candidates:
        return None
    return max(candidates, key=_safe_mtime)


def list_project_timelines(draft_dir: Path) -> List[Dict]:
    """
    Liệt kê toàn bộ các Timeline hiện có bên trong 1 Project CapCut bằng cách đồng bộ cả 3 nguồn:
      1. `timeline_layout.json` (CapCut ghi ngay lập tức khi tạo/đổi tên timeline lúc đang mở project)
      2. `Timelines/project.json`
      3. Các thư mục con `Timelines/<uuid>/draft_content.json` trên ổ đĩa
    Kèm theo số cảnh video, số đoạn nhạc, thời lượng và trạng thái đang active (`is_main`).
    """
    draft_dir = Path(draft_dir)
    tl_root = draft_dir / "Timelines"
    proj_json = tl_root / "project.json"
    layout_json = draft_dir / "timeline_layout.json"
    out: List[Dict] = []

    def _inspect_tl_file(p: Optional[Path]) -> Dict:
        res = {"cuts_count": 0, "audio_count": 0, "duration_sec": 0.0, "transitions_count": 0, "zoom_count": 0, "dc_name": ""}
        if not p or not _safe_is_file(p):
            return res
        try:
            raw = p.read_text(encoding="utf-8", errors="replace").strip()
            if not raw.startswith("{"):
                return res
            d = json.loads(raw)
            res["dc_name"] = str(d.get("name") or "").strip()
            res["duration_sec"] = round(float(d.get("duration") or 0) / US_PER_SEC, 2)
            v_tracks = [t for t in d.get("tracks", []) if t.get("type") == "video"]
            a_tracks = [t for t in d.get("tracks", []) if t.get("type") == "audio"]
            if v_tracks:
                segs = v_tracks[0].get("segments", [])
                res["cuts_count"] = len(segs)
                res["zoom_count"] = sum(1 for s in segs if s.get("common_keyframes"))
            if a_tracks:
                res["audio_count"] = len(a_tracks[0].get("segments", []))
            res["transitions_count"] = len((d.get("materials") or {}).get("transitions", []))
        except Exception:
            pass
        return res

    main_id = ""
    proj_names: Dict[str, str] = {}
    deleted_ids = set()
    ordered_ids: List[str] = []

    if _safe_is_file(proj_json):
        try:
            p_data = json.loads(proj_json.read_text(encoding="utf-8", errors="replace"))
            main_id = str(p_data.get("main_timeline_id") or "").strip()
            for tl_item in p_data.get("timelines", []):
                tid = str(tl_item.get("id") or "").strip()
                if not tid:
                    continue
                if tl_item.get("is_marked_delete"):
                    deleted_ids.add(tid)
                    continue
                tname = str(tl_item.get("name") or "").strip()
                if tname:
                    proj_names[tid] = tname
                if tid not in ordered_ids:
                    ordered_ids.append(tid)
        except Exception:
            pass

    layout_names: Dict[str, str] = {}
    if _safe_is_file(layout_json):
        try:
            l_data = json.loads(layout_json.read_text(encoding="utf-8", errors="replace"))
            for dock in l_data.get("dockItems", []):
                tids = dock.get("timelineIds") or []
                tnames = dock.get("timelineNames") or []
                for idx, raw_tid in enumerate(tids):
                    tid = str(raw_tid or "").strip()
                    if not tid or tid in deleted_ids:
                        continue
                    if idx < len(tnames) and str(tnames[idx] or "").strip():
                        layout_names[tid] = str(tnames[idx]).strip()
                    if tid not in ordered_ids:
                        ordered_ids.append(tid)
        except Exception:
            pass

    has_valid_sub_timelines = False
    if _safe_is_dir(tl_root):
        try:
            valid_subs = []
            for sub in tl_root.iterdir():
                if _safe_is_dir(sub) and _safe_is_file(sub / "draft_content.json"):
                    valid_subs.append(sub)
            has_valid_sub_timelines = len(valid_subs) > 0
            subdirs = sorted(valid_subs, key=_safe_ctime)
            for sub in subdirs:
                tid = sub.name
                if tid not in deleted_ids and tid not in ordered_ids:
                    ordered_ids.append(tid)
        except Exception:
            pass

    if not main_id and ordered_ids:
        main_id = ordered_ids[0]

    for idx, tid in enumerate(ordered_ids):
        tl_c = tl_root / tid / "draft_content.json"
        if not _safe_is_file(tl_c) and not has_valid_sub_timelines and tid == main_id and _safe_is_file(draft_dir / "draft_content.json"):
            tl_c = draft_dir / "draft_content.json"
        if not _safe_is_file(tl_c):
            continue
        stats = _inspect_tl_file(tl_c)
        dc_name = stats.pop("dc_name", "")
        # Ưu tiên tên từ project.json / timeline_layout.json / draft_content.json
        p_name = proj_names.get(tid, "")
        l_name = layout_names.get(tid, "")
        if l_name and (not p_name or p_name.startswith("Timeline ")):
            tname = l_name
        elif p_name:
            tname = p_name
        elif dc_name:
            tname = dc_name
        else:
            tname = f"Dòng thời gian {idx + 1:02d}"
        out.append({
            "id": tid,
            "name": tname,
            "is_main": tid == main_id,
            "content_path": str(tl_c),
            **stats,
        })

    if out and not any(x.get("is_main") for x in out):
        out[0]["is_main"] = True

    if not out:
        fallback_p = _find_draft_json(draft_dir)
        stats = _inspect_tl_file(fallback_p) if fallback_p else {
            "cuts_count": 0, "audio_count": 0, "duration_sec": 0.0, "transitions_count": 0, "zoom_count": 0
        }
        stats.pop("dc_name", None)
        tid = "main"
        if fallback_p and fallback_p.parent.parent == tl_root:
            tid = fallback_p.parent.name
        out.append({
            "id": tid,
            "name": "Dòng thời gian 01",
            "is_main": True,
            "content_path": str(fallback_p) if fallback_p else "",
            **stats,
        })
    return out


def resolve_draft_dir(
    draft_dir: Optional[str] = None,
    draft_name: Optional[str] = None,
    drafts_root: Optional[str] = None,
) -> Path:
    """Xác định thư mục Draft CapCut từ đường dẫn trực tiếp hoặc tên Draft (mặc định lấy Draft mới sửa gần nhất)."""
    if draft_dir:
        p = Path(draft_dir)
        if not p.exists():
            raise FileNotFoundError(f"Không tìm thấy thư mục CapCut Draft: {p}")
        return p.resolve()

    drafts = list_capcut_drafts(drafts_root)
    if not drafts:
        raise FileNotFoundError(
            "Không tìm thấy thư mục CapCut Drafts tự động. "
            "Hãy truyền `--draft-dir \"<đường_dẫn_tới_draft>\"`."
        )
    if draft_name:
        key = draft_name.strip().lower()
        for d in drafts:
            if d["name"].lower() == key:
                return Path(d["draft_dir"])
        for d in drafts:
            if key in d["name"].lower():
                return Path(d["draft_dir"])
        avail = [d["name"] for d in drafts[:15]]
        raise FileNotFoundError(f"Không tìm thấy Draft '{draft_name}'. Các Draft hiện có: {avail}")

    return Path(drafts[0]["draft_dir"])


def load_draft_json(draft_dir: Path, timeline_id: Optional[str] = None) -> Dict:
    p = _find_draft_json(draft_dir, timeline_id=timeline_id)
    if not p:
        raise FileNotFoundError(f"Không tìm thấy draft_content.json hoặc draft_info.json trong: {draft_dir}")
    raw = p.read_text(encoding="utf-8", errors="replace").strip()
    if not raw.startswith("{"):
        raise RuntimeError(
            f"File '{p.name}' đang bị mã hoá bởi phiên bản CapCut mới. "
            "Hãy dùng chế độ tạo Draft mới từ file nhạc (`--audio`) hoặc tắt mã hoá draft."
        )
    return json.loads(raw)


def _collect_draft_meta_materials(draft_dir: Path) -> List[Dict]:
    """
    Thu thập danh sách items từ `draft_meta_info.json`, `.auto_edit_staged/draft_meta_info.json`
    và `draft_meta_info.json.bak` để không bao giờ bị mất source/audio vừa import khi CapCut đang mở.
    """
    out_items: List[Dict] = []
    for cand in (
        draft_dir / "draft_meta_info.json",
        draft_dir / ".auto_edit_staged" / "draft_meta_info.json",
        draft_dir / "draft_meta_info.json.bak",
    ):
        if not _safe_is_file(cand):
            continue
        try:
            mdata = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
            for group in mdata.get("draft_materials", []):
                for item in group.get("value", []):
                    if isinstance(item, dict):
                        out_items.append(item)
        except Exception:
            continue
    return out_items


def extract_audio_from_draft_meta(
    draft_dir: Path,
    timeline_fps: float = DEFAULT_FPS,
) -> List[Dict]:
    """
    Trích xuất danh sách bài nhạc đã import vào Media Bin (`draft_meta_info.json`)
    khi người dùng mới import nhạc vào project mà chưa kéo xuống Audio Track trên Timeline.
    """
    all_meta_items = _collect_draft_meta_materials(draft_dir)
    if not all_meta_items:
        return []

    audio_exts = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".wma"}
    audio_clips: List[Dict] = []
    seen = set()
    cur_frame = 0
    for m in all_meta_items:
        mtype = (m.get("metetype") or m.get("type") or "").lower()
        fpath = os.path.normpath(m.get("file_Path") or m.get("path") or "") if (m.get("file_Path") or m.get("path")) else ""
        if not fpath:
            continue
        ext = Path(fpath).suffix.lower()
        if mtype != "music" and ext not in audio_exts:
            continue
        key = fpath.lower()
        if key in seen:
            continue
        seen.add(key)
        dur_us = int(m.get("duration") or 0)
        dur_sec = dur_us / US_PER_SEC if dur_us > 1000 else float(dur_us)
        if dur_sec <= 0.1 and _safe_is_file(Path(fpath)):
            try:
                import av
                c = av.open(fpath)
                if c.duration:
                    dur_sec = float(c.duration) / 1_000_000.0
                c.close()
            except Exception:
                pass
        if dur_sec <= 0.1:
            continue
        dur_frames = max(1, int(round(dur_sec * timeline_fps)))
        rec_in_frame = cur_frame
        rec_out_frame = cur_frame + dur_frames
        cur_frame = rec_out_frame
        audio_clips.append({
            "name": m.get("extra_info") or Path(fpath).name,
            "file_path": fpath,
            "media_id": str(m.get("id") or ""),
            "record_start_frame": rec_in_frame,
            "record_end_frame": rec_out_frame,
            "record_offset_frames": rec_in_frame,
            "duration_frames": dur_frames,
            "duration_sec": round(dur_sec, 4),
            "source_start_frame": 0,
            "source_start_sec": 0.0,
            "start_offset_sec": 0.0,
            "source_fps": timeline_fps,
        })
    return audio_clips


def extract_audio_from_draft(
    draft: Dict,
    timeline_fps: float = DEFAULT_FPS,
    audio_track_index: int = 0,
    draft_dir: Optional[Path] = None,
) -> List[Dict]:
    """
    Trích xuất danh sách các đoạn nhạc trên Audio Track của CapCut Draft.
    Nếu chưa kéo nhạc xuống Timeline nhưng đã import nhạc vào Media Bin (`draft_meta_info.json`),
    tự động lấy danh sách nhạc từ Media Bin.
    """
    materials = draft.get("materials", {})
    audio_mats = {m["id"]: m for m in materials.get("audios", []) if isinstance(m, dict) and "id" in m}
    video_mats = {m["id"]: m for m in materials.get("videos", []) if isinstance(m, dict) and "id" in m}

    audio_tracks = [t for t in draft.get("tracks", []) if t.get("type") == "audio"]
    segments = []
    if audio_tracks:
        chosen_track = audio_tracks[min(max(0, audio_track_index), len(audio_tracks) - 1)]
        segments = sorted(
            chosen_track.get("segments", []),
            key=lambda s: int((s.get("target_timerange") or {}).get("start", 0)),
        )

    audio_clips: List[Dict] = []
    for seg in segments:
        mat_id = seg.get("material_id", "")
        mat = audio_mats.get(mat_id) or video_mats.get(mat_id) or {}
        fpath = mat.get("path") or mat.get("file_path") or ""
        name = mat.get("name") or mat.get("material_name") or (Path(fpath).name if fpath else mat_id)

        src_tr = seg.get("source_timerange") or {}
        tgt_tr = seg.get("target_timerange") or {}
        src_start_sec = float(src_tr.get("start", 0)) / US_PER_SEC
        tgt_start_sec = float(tgt_tr.get("start", 0)) / US_PER_SEC
        tgt_dur_sec = float(tgt_tr.get("duration", 0)) / US_PER_SEC
        if tgt_dur_sec <= 0.1:
            continue

        rec_in_frame = int(round(tgt_start_sec * timeline_fps))
        rec_out_frame = int(round((tgt_start_sec + tgt_dur_sec) * timeline_fps))
        dur_frames = max(1, rec_out_frame - rec_in_frame)

        audio_clips.append({
            "name": name,
            "file_path": fpath,
            "media_id": mat_id,
            "record_start_frame": rec_in_frame,
            "record_end_frame": rec_out_frame,
            "record_offset_frames": rec_in_frame,
            "duration_frames": dur_frames,
            "duration_sec": round(tgt_dur_sec, 4),
            "source_start_frame": int(round(src_start_sec * timeline_fps)),
            "source_start_sec": round(src_start_sec, 4),
            "start_offset_sec": round(src_start_sec, 4),
            "source_fps": timeline_fps,
        })

    if not audio_clips and draft_dir is not None:
        audio_clips = extract_audio_from_draft_meta(draft_dir, timeline_fps=timeline_fps)

    if not audio_clips and draft_dir is not None:
        # Dự phòng: nếu timeline mới tạo chưa có nhạc riêng, kiểm tra các timeline khác trong cùng project
        for tl_info in list_project_timelines(draft_dir):
            c_path = tl_info.get("content_path")
            if not c_path or not Path(c_path).exists():
                continue
            try:
                other_d = json.loads(Path(c_path).read_text(encoding="utf-8", errors="replace"))
                other_audios = extract_audio_from_draft(
                    other_d,
                    timeline_fps=timeline_fps,
                    audio_track_index=audio_track_index,
                    draft_dir=None,
                )
                if other_audios:
                    audio_clips = other_audios
                    break
            except Exception:
                continue

    if not audio_clips:
        raise RuntimeError("Không tìm thấy bài nhạc nào trên Track Audio hoặc trong Media Bin của CapCut Draft!")
    return audio_clips


def extract_catalog_from_draft_meta(
    draft_dir: Path,
    min_duration: float = 2.0,
    default_fps: float = DEFAULT_FPS,
) -> List[Dict]:
    """
    Trích xuất danh sách video source đã được import sẵn trong Media Bin của CapCut Draft
    (`draft_meta_info.json` + cấu trúc thư mục trong `draft_virtual_store.json`).
    """
    all_meta_items = _collect_draft_meta_materials(draft_dir)
    if not all_meta_items:
        return []

    folder_names: Dict[str, str] = {}
    child_to_parent: Dict[str, str] = {}
    for vs_cand in (
        draft_dir / "draft_virtual_store.json.bak",
        draft_dir / "draft_virtual_store.json",
        draft_dir / ".auto_edit_staged" / "draft_virtual_store.json",
    ):
        if not _safe_is_file(vs_cand):
            continue
        try:
            vs = json.loads(vs_cand.read_text(encoding="utf-8", errors="replace"))
            for section in vs.get("draft_virtual_store", []):
                if section.get("type") == 0:
                    for node in section.get("value", []):
                        fid = str(node.get("id") or "").strip().lower()
                        if fid:
                            folder_names[fid] = str(node.get("display_name") or "").strip()
                elif section.get("type") == 1:
                    for link in section.get("value", []):
                        cid = str(link.get("child_id") or "").strip().lower()
                        pid = str(link.get("parent_id") or "").strip().lower()
                        if cid:
                            child_to_parent[cid] = pid
        except Exception:
            continue

    def _resolve_folder_chain(item_id: str) -> str:
        parts: List[str] = []
        curr = child_to_parent.get(str(item_id or "").strip().lower(), "")
        visited = set()
        while curr and curr not in visited:
            visited.add(curr)
            fname = (folder_names.get(curr, "") or "").strip()
            if fname:
                parts.append(fname)
            curr = child_to_parent.get(curr, "")
        parts.reverse()
        dedup: List[str] = []
        for p in parts:
            if not dedup or dedup[-1].lower() != p.lower():
                dedup.append(p)
        return dedup[-1] if dedup else ""

    out: List[Dict] = []
    seen = set()
    for m in all_meta_items:
        mtype = (m.get("metetype") or m.get("type") or "").lower()
        fpath = os.path.normpath(m.get("file_Path") or m.get("path") or "") if (m.get("file_Path") or m.get("path")) else ""
        if not fpath:
            continue
        ext = Path(fpath).suffix.lower()
        if mtype not in ("video", "photo") and ext not in (".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm"):
            continue
        key = fpath.lower()
        if key in seen:
            continue
        seen.add(key)
        dur_us = int(m.get("duration") or 0)
        w_val = int(m.get("width") or 3840)
        h_val = int(m.get("height") or 2160)
        fps = float(default_fps)
        if (dur_us <= 0 or dur_us == 10_000_000) and os.path.isfile(fpath):
            cached_vp = None
            try:
                from media_cache import get_cached_video_probe, put_cached_video_probe
                cached_vp = get_cached_video_probe(fpath)
            except Exception:
                put_cached_video_probe = None  # type: ignore
            if cached_vp is not None:
                dur_us = int(round(float(cached_vp["duration"]) * US_PER_SEC))
                if cached_vp.get("width") and cached_vp.get("height"):
                    w_val, h_val = int(cached_vp["width"]), int(cached_vp["height"])
                if cached_vp.get("fps"):
                    fps = float(cached_vp["fps"])
            else:
                try:
                    import av
                    cont = av.open(fpath)
                    v_streams = [s for s in cont.streams if s.type == "video"]
                    if v_streams:
                        vs = v_streams[0]
                        if vs.width and vs.height:
                            w_val, h_val = int(vs.width), int(vs.height)
                        if vs.average_rate:
                            fps = float(vs.average_rate)
                        if vs.duration and vs.time_base:
                            dur_us = int(round(float(vs.duration * vs.time_base) * US_PER_SEC))
                    if (dur_us <= 0 or dur_us == 10_000_000) and cont.duration:
                        dur_us = int(cont.duration)
                    cont.close()
                    if dur_us > 100_000 and put_cached_video_probe is not None:
                        try:
                            put_cached_video_probe(fpath, dur_us / US_PER_SEC, w_val, h_val, fps=fps)
                        except Exception:
                            pass
                except Exception:
                    pass
        dur_sec = dur_us / US_PER_SEC if dur_us > 1000 else float(dur_us)
        if dur_sec < min_duration:
            continue
        frames = max(1, int(round(dur_sec * fps)))
        rel_folder = _resolve_folder_chain(str(m.get("id", "")))
        if not rel_folder:
            rel_folder = Path(fpath).parent.name
        out.append({
            "media_id": str(m.get("id") or ""),
            "name": m.get("extra_info") or Path(fpath).name,
            "file_path": fpath,
            "fps": round(fps, 3),
            "frames": frames,
            "duration": round(dur_sec, 4),
            "width": w_val,
            "height": h_val,
            "bin_name": rel_folder,
            "relative_folder": rel_folder,
            "from_capcut_meta": True,
        })
    return out


def export_capcut_context(
    draft_dir: Path,
    source_dirs: Optional[List[str]] = None,
    media_pool_json: Optional[str] = None,
    sub_bin: str = "all",
    audio_track_index: int = 0,
    timeline_fps: float = DEFAULT_FPS,
    timeline_id: Optional[str] = None,
    allow_empty_audio: bool = False,
) -> Dict:
    """Xuất context từ CapCut Draft + kho video source ra cấu trúc chuẩn tương thích `plan_cuts.py`."""
    draft = load_draft_json(draft_dir, timeline_id=timeline_id)
    canvas = draft.get("canvas_config") or {}
    audio_clips: List[Dict] = []
    try:
        audio_clips = extract_audio_from_draft(
            draft,
            timeline_fps=timeline_fps,
            audio_track_index=audio_track_index,
            draft_dir=draft_dir,
        )
    except Exception:
        try:
            fallback_draft = load_draft_json(draft_dir, timeline_id=None)
            audio_clips = extract_audio_from_draft(
                fallback_draft,
                timeline_fps=timeline_fps,
                audio_track_index=audio_track_index,
                draft_dir=draft_dir,
            )
        except Exception:
            if not allow_empty_audio:
                raise
            audio_clips = []
    end_frame = max((a["record_end_frame"] for a in audio_clips), default=0)

    catalog: List[Dict] = []
    if source_dirs or media_pool_json:
        try:
            catalog = load_source_catalog(source_dirs=source_dirs, media_pool_json=media_pool_json, min_duration=2.0)
        except Exception:
            catalog = []

    draft_meta_catalog = extract_catalog_from_draft_meta(draft_dir, min_duration=2.0, default_fps=timeline_fps)
    seen_paths = {(c.get("file_path") or "").lower() for c in catalog if c.get("file_path")}
    for dmc in draft_meta_catalog:
        fp_low = (dmc.get("file_path") or "").lower()
        if fp_low and fp_low not in seen_paths:
            seen_paths.add(fp_low)
            catalog.append(dmc)
    if sub_bin and sub_bin.lower() not in ("all", "auto"):
        wanted = {x.strip().lower() for x in sub_bin.split(",") if x.strip()}
        filtered = [
            c for c in catalog
            if any(w in (c.get("bin_name") or "").lower() for w in wanted)
        ]
        if filtered:
            catalog = filtered
    elif sub_bin.lower() == "auto":
        dname = draft_dir.name.lower()
        subs = sorted({(c.get("bin_name") or "").split("/")[-1] for c in catalog if c.get("bin_name")})
        matched = [s for s in subs if len(s) >= 3 and s.lower() in dname]
        if matched:
            mset = {s.lower() for s in matched}
            catalog = [c for c in catalog if (c.get("bin_name") or "").split("/")[-1].lower() in mset]

    clips_out = [
        {
            "media_id": c.get("media_id", ""),
            "name": c["name"],
            "file_path": c["file_path"],
            "fps": c["fps"],
            "frames": c["frames"],
            "duration_sec": c["duration"],
            "width": c.get("width", 3840),
            "height": c.get("height", 2160),
            "has_video": True,
            "online": True,
            "bin_name": c.get("bin_name", ""),
            "relative_folder": c.get("relative_folder") or c.get("bin_name", ""),
            "from_capcut_meta": bool(c.get("from_capcut_meta", False)),
        }
        for c in catalog
    ]
    sub_bins = sorted({(c.get("bin_name") or "").split("/")[-1] for c in clips_out if c.get("bin_name")})

    return {
        "project": "CapCut Draft",
        "timeline": {
            "name": draft_dir.name,
            "unique_id": draft.get("id", draft_dir.name),
            "draft_dir": str(draft_dir.resolve()),
            "fps": float(timeline_fps),
            "start_frame": 0,
            "end_frame": end_frame,
            "duration_frames": end_frame,
            "duration_sec": round(end_frame / float(timeline_fps), 4),
            "width": str(canvas.get("width", 3840)),
            "height": str(canvas.get("height", 2160)),
            "mismatch_behavior": "scaleToCrop",
            "video_tracks": sum(1 for t in draft.get("tracks", []) if t.get("type") == "video"),
            "audio_tracks": sum(1 for t in draft.get("tracks", []) if t.get("type") == "audio"),
            "existing_v1_clips": sum(
                len(t.get("segments", [])) for t in draft.get("tracks", []) if t.get("type") == "video"
            ),
        },
        "audio": audio_clips,
        "source_bin": ",".join(source_dirs or []) or (media_pool_json or ""),
        "source_sub_bins": sub_bins,
        "clips": clips_out,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Đọc CapCut PC Draft + kho source -> capcut_context.json")
    ap.add_argument("--list-drafts", action="store_true", help="Liệt kê các Draft CapCut trên máy")
    ap.add_argument("--draft-dir", default=None, help="Đường dẫn trực tiếp tới thư mục Draft CapCut")
    ap.add_argument("--draft-name", default=None, help="Tên Draft trong CapCut (mặc định: Draft mới nhất)")
    ap.add_argument("--drafts-root", default=None, help="Thư mục gốc chứa các Draft CapCut")
    ap.add_argument("--source-dir", "-s", nargs="+", default=None, help="Thư mục chứa video source")
    ap.add_argument("--media-pool-json", "-p", default=None, help="Hoặc file JSON chứa danh sách source clips")
    ap.add_argument("--sub-bin", default="all", help='"all" | "auto" | "SPAIN,BALI"')
    ap.add_argument("--output", "-o", default="capcut_context.json")
    args = ap.parse_args()

    if args.list_drafts:
        drafts = list_capcut_drafts(args.drafts_root)
        print(f"Tìm thấy {len(drafts)} CapCut Draft(s):")
        for i, d in enumerate(drafts, 1):
            print(f"  {i:>2}. {d['name']:<32} -> {d['draft_dir']}")
        return

    draft_dir = resolve_draft_dir(args.draft_dir, args.draft_name, args.drafts_root)
    ctx = export_capcut_context(
        draft_dir=draft_dir,
        source_dirs=args.source_dir,
        media_pool_json=args.media_pool_json,
        sub_bin=args.sub_bin,
    )
    Path(args.output).write_text(json.dumps(ctx, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[OK] Đã xuất CapCut context ({len(ctx['audio'])} bài nhạc, {len(ctx['clips'])} source clips) -> {args.output}")


if __name__ == "__main__":
    main()
