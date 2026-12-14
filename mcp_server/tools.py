# -*- coding: utf-8 -*-
"""
tools.py — Bộ 15 công cụ MCP cho Thợ Dựng — CapCut Cloud (v0.2.2)
Kết nối trực tiếp Local Bridge (127.0.0.1:18936) + Cloud Pro Tools (Loop 12h, Logo 4 góc, SFX, Chapters, Recovery).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

CLOUD_ROOT = Path(__file__).resolve().parent.parent
CLIENT_ENGINE = CLOUD_ROOT / "client_engine"
WORK_ROOT = CLIENT_ENGINE / "output_capcut"

import cloud_pro_tools as cpt


def _load_ports() -> tuple[int, int]:
    cfg_p = CLOUD_ROOT / "cloud_config.json"
    cloud_port, bridge_port = 18980, 18936
    if cfg_p.is_file():
        try:
            cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
            cloud_port = int(cfg.get("cloud_port") or cloud_port)
            bridge_port = int(cfg.get("bridge_port") or bridge_port)
        except Exception:
            pass
    return cloud_port, bridge_port


def _bridge_base() -> str:
    _, bp = _load_ports()
    return f"http://127.0.0.1:{bp}"


def _http_json(method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 20.0) -> Dict[str, Any]:
    url = f"{_bridge_base()}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(err_body)
            parsed.setdefault("http_status", he.code)
            return parsed
        except Exception:
            return {"ok": False, "http_status": he.code, "error": err_body or str(he)}
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Không kết nối được Thợ Dựng CapCut Cloud Bridge ({url}): {exc}. Hãy mở ThoDungCloud.exe hoặc gọi cc_health với auto_start=true.",
        }


def _ensure_cloud_running(auto_start: bool = False) -> Dict[str, Any]:
    info = _http_json("GET", "/api/bridge_info", timeout=3.0)
    if info.get("ok") or info.get("bridge_port"):
        return {"running": True, "bridge_info": info}
    if not auto_start:
        return {"running": False, "error": info.get("error", "Bridge chưa chạy")}
    exe = CLOUD_ROOT / "ThoDungCloud.exe"
    if exe.is_file():
        subprocess.Popen([str(exe)], cwd=str(CLOUD_ROOT))
        for _ in range(16):
            time.sleep(0.5)
            chk = _http_json("GET", "/api/bridge_info", timeout=2.0)
            if chk.get("ok") or chk.get("bridge_port"):
                return {"running": True, "started": True, "bridge_info": chk}
    return {"running": False, "error": f"Đã thử khởi chạy {exe} nhưng Bridge chưa phản hồi."}


# ---------------------------------------------------------------------------
# HANDLERS
# ---------------------------------------------------------------------------

def h_health(args: Dict[str, Any]) -> Dict[str, Any]:
    st = _ensure_cloud_running(auto_start=bool(args.get("auto_start", False)))
    if not st.get("running"):
        return {"ok": False, **st}
    lic = _http_json("GET", "/api/license_status", timeout=5.0)
    rec = _http_json("GET", "/api/recovery_state", timeout=5.0)
    cp, bp = _load_ports()
    return {
        "ok": True,
        "cloud_root": str(CLOUD_ROOT),
        "hosting_url": f"http://127.0.0.1:{cp}/",
        "bridge_url": f"http://127.0.0.1:{bp}",
        "bridge_info": st.get("bridge_info"),
        "license_status": lic,
        "has_recovery": bool(rec.get("has_recovery")),
    }


def h_list_drafts(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("GET", "/api/drafts", timeout=20.0)


def h_inspect_draft(args: Dict[str, Any]) -> Dict[str, Any]:
    qs: Dict[str, str] = {}
    if args.get("draft_name"):
        qs["draft_name"] = str(args["draft_name"])
    if args.get("draft_dir"):
        qs["draft_dir"] = str(args["draft_dir"])
    if args.get("timeline_id"):
        qs["timeline_id"] = str(args["timeline_id"])
    q = ("?" + urllib.parse.urlencode(qs)) if qs else ""
    return _http_json("GET", f"/api/inspect_draft{q}", timeout=25.0)


def h_refresh_timeline(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("POST", "/api/refresh_timeline", body={
        "draft_name": args.get("draft_name") or "",
        "draft_dir": args.get("draft_dir") or "",
        "timeline_id": args.get("timeline_id") or "",
        "sync_capcut": bool(args.get("sync_capcut", True)),
    }, timeout=25.0)


def h_create_timeline(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("POST", "/api/create_timeline", body={
        "draft_name": args.get("draft_name") or "",
        "draft_dir": args.get("draft_dir") or "",
        "timeline_name": args.get("timeline_name") or "",
    }, timeout=20.0)


def h_select_timeline(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("POST", "/api/select_timeline", body={
        "draft_name": args.get("draft_name") or "",
        "draft_dir": args.get("draft_dir") or "",
        "timeline_id": str(args.get("timeline_id") or ""),
    }, timeout=20.0)


def h_run_edit(args: Dict[str, Any]) -> Dict[str, Any]:
    payload = {
        "workflow_mode": str(args.get("workflow_mode") or "in_project"),
        "draft_name": args.get("draft_name") or "",
        "draft_dir": args.get("draft_dir") or "",
        "timeline_id": args.get("timeline_id") or None,
        "create_new_timeline": bool(args.get("create_new_timeline", False)),
        "new_timeline_name": args.get("new_timeline_name") or None,
        "style": str(args.get("style") or "chill").lower(),
        "shotlist_path": str(args.get("shotlist_path") or ""),
        "aspect_ratio": str(args.get("aspect_ratio") or "16:9"),
        "auto_zoom": str(args.get("auto_zoom") or "accurate"),
        "auto_grade": bool(args.get("auto_grade", True)),
        "color_preset": str(args.get("color_preset") or "default_clean"),
        "group_by_location": bool(args.get("group_by_location", True)),
        "normalize_audio": bool(args.get("normalize_audio", True)),
        "audio_fade": bool(args.get("audio_fade", True)),
        "selected_bins": args.get("selected_bins"),
        "selected_audio_paths": args.get("selected_audio_paths"),
        "source_dirs": args.get("source_dirs") or [],
        "audio_files": args.get("audio_files") or [],
        "random_audio": bool(args.get("random_audio", False)),
        "seed": int(args.get("seed", 7)),
    }
    return _http_json("POST", "/api/run_edit", body=payload, timeout=20.0)


def h_run_edit_queue(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("POST", "/api/run_edit_queue", body={
        "items": list(args.get("items") or []),
        "base_params": dict(args.get("base_params") or {}),
    }, timeout=20.0)


def h_run_render_queue(args: Dict[str, Any]) -> Dict[str, Any]:
    loop_min = float(args.get("loop_target_minutes") or 0.0)
    loop_sec = float(args.get("loop_target_sec") or (loop_min * 60.0))
    payload = {
        "items": list(args.get("items") or []),
        "queue_mode": "render_mp4",
        "resolution": str(args.get("resolution") or "1080p").lower(),
        "output_dir": str(args.get("output_dir") or ""),
        "output_filename": str(args.get("output_filename") or ""),
        "loop_enabled": bool(args.get("loop_enabled", False)),
        "loop_target_sec": min(loop_sec, cpt.MAX_LOOP_DURATION_SEC),
        "loop_auto_trim": bool(args.get("loop_auto_trim", True)),
        "trim_silence": bool(args.get("trim_silence", True)),
        "sfx_path": str(args.get("sfx_path") or ""),
        "sfx_volume": float(args.get("sfx_volume") if args.get("sfx_volume") is not None else 0.15),
        "logo_path": str(args.get("logo_path") or ""),
        "logo_corner": str(args.get("logo_corner") or "top_right"),
        "logo_scale_pct": float(args.get("logo_scale_pct") if args.get("logo_scale_pct") is not None else 0.12),
        "logo_opacity": float(args.get("logo_opacity") if args.get("logo_opacity") is not None else 0.90),
        "base_params": dict(args.get("base_params") or {}),
    }
    return _http_json("POST", "/api/run_render_queue", body=payload, timeout=20.0)


def h_job_status(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("GET", "/api/job_status", timeout=10.0)


def h_job_control(args: Dict[str, Any]) -> Dict[str, Any]:
    act = str(args.get("action") or "").strip().lower()
    if act == "pause":
        return _http_json("POST", "/api/job_pause", body={}, timeout=10.0)
    if act == "stop":
        return _http_json("POST", "/api/job_stop", body={}, timeout=10.0)
    return {"ok": False, "error": "action phải là 'pause' hoặc 'stop'"}


def h_sfx_library(args: Dict[str, Any]) -> Dict[str, Any]:
    act = str(args.get("action") or "list").strip().lower()
    if act == "list":
        return {"ok": True, "items": cpt.load_sfx_library(WORK_ROOT, app_dir=CLIENT_ENGINE)}
    if act == "add":
        paths = [str(p) for p in (args.get("paths") or []) if str(p).strip()]
        items = cpt.import_sfx_files(WORK_ROOT, paths, app_dir=CLIENT_ENGINE)
        return {"ok": True, "added_requested": len(paths), "items": items}
    if act == "remove":
        path = str(args.get("path") or "").strip()
        items = cpt.remove_sfx_file(WORK_ROOT, path, app_dir=CLIENT_ENGINE)
        return {"ok": True, "items": items}
    return {"ok": False, "error": "action phải là 'list', 'add' hoặc 'remove'"}


def h_recovery_manage(args: Dict[str, Any]) -> Dict[str, Any]:
    act = str(args.get("action") or "status").strip().lower()
    if act == "status":
        return _http_json("GET", "/api/recovery_state", timeout=10.0)
    if act == "resume":
        return _http_json("POST", "/api/recovery_resume", body={}, timeout=15.0)
    if act == "dismiss":
        return _http_json("POST", "/api/recovery_dismiss", body={}, timeout=10.0)
    return {"ok": False, "error": "action phải là 'status', 'resume' hoặc 'dismiss'"}


def h_plan_loop_preview(args: Dict[str, Any]) -> Dict[str, Any]:
    base_v = float(args.get("base_video_dur") or 600.0)
    tracks_in = args.get("tracks") or []
    durs = [float(t.get("duration") or 0.0) for t in tracks_in if isinstance(t, dict)]
    target_sec = float(args.get("target_minutes") or 180.0) * 60.0
    plan = cpt.compute_loop_plan(
        base_video_dur=base_v,
        track_durations=durs,
        target_sec=target_sec,
        auto_trim=bool(args.get("auto_trim", True)),
    )
    chapters = cpt.format_youtube_chapters(tracks_in, loop_plan=plan) if tracks_in else ""
    logo_spec = None
    if args.get("logo_path"):
        res = str(args.get("resolution") or "1080p").lower()
        vert = str(args.get("aspect_ratio") or "16:9") == "9:16"
        w, h = ((2160, 3840) if res == "4k" else (1080, 1920)) if vert else ((3840, 2160) if res == "4k" else (1920, 1080))
        logo_spec = cpt.compute_logo_overlay_spec(
            logo_path=str(args["logo_path"]),
            corner=str(args.get("logo_corner") or "top_right"),
            target_w=w,
            target_h=h,
            scale_pct=float(args.get("logo_scale_pct") or 0.12),
            opacity=float(args.get("logo_opacity") or 0.90),
        )
    return {"ok": True, "loop_plan": plan, "chapters_preview": chapters[:2500], "logo_spec": logo_spec}


def h_submit_feedback(args: Dict[str, Any]) -> Dict[str, Any]:
    return _http_json("POST", "/api/submit_feedback", body={
        "category": str(args.get("category") or "bug"),
        "message": str(args.get("message") or ""),
    }, timeout=15.0)


# ---------------------------------------------------------------------------
# MCP TOOL DEFINITIONS
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "cc_health",
        "description": "Kiểm tra trạng thái Thợ Dựng CapCut Cloud Bridge (18936), Hosting (18980), bản quyền và hàng đợi phục hồi. Có thể bật auto_start=true để tự khởi chạy ThoDungCloud.exe.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_start": {"type": "boolean", "description": "Tự mở ThoDungCloud.exe nếu Bridge chưa chạy."},
            },
        },
    },
    {
        "name": "cc_list_drafts",
        "description": "Liệt kê toàn bộ Project/Draft CapCut PC và Project đang mở hiện tại.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cc_inspect_draft",
        "description": "Đọc chi tiết 1 Project CapCut (danh sách Timelines, Folder Bins, số clip video và danh sách bài nhạc).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "draft_name": {"type": "string", "description": "Tên Project CapCut."},
                "draft_dir": {"type": "string", "description": "Đường dẫn tuyệt đối tới thư mục Draft CapCut (tùy chọn)."},
                "timeline_id": {"type": "string", "description": "ID Timeline cần xem (tùy chọn)."},
            },
        },
    },
    {
        "name": "cc_refresh_timeline",
        "description": "Đồng bộ lại Media Bin và Timeline đang mở trong CapCut PC.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "draft_name": {"type": "string"},
                "draft_dir": {"type": "string"},
                "timeline_id": {"type": "string"},
                "sync_capcut": {"type": "boolean"},
            },
        },
    },
    {
        "name": "cc_create_timeline",
        "description": "Tạo Timeline mới trong Project CapCut.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "draft_name": {"type": "string"},
                "draft_dir": {"type": "string"},
                "timeline_name": {"type": "string"},
            },
        },
    },
    {
        "name": "cc_select_timeline",
        "description": "Chuyển sang Timeline chỉ định trong Project CapCut.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "draft_name": {"type": "string"},
                "draft_dir": {"type": "string"},
                "timeline_id": {"type": "string"},
            },
            "required": ["timeline_id"],
        },
    },
    {
        "name": "cc_run_edit",
        "description": "Chạy dựng tự động (Auto-Edit + AutoGrade v5.4.3) trên Project CapCut Cloud. Hỗ trợ style: chill, groovy, relax, story (kèm shotlist_path .md/.json).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_mode": {"type": "string", "enum": ["in_project", "local_files"]},
                "draft_name": {"type": "string"},
                "draft_dir": {"type": "string"},
                "timeline_id": {"type": "string"},
                "create_new_timeline": {"type": "boolean"},
                "new_timeline_name": {"type": "string"},
                "style": {"type": "string", "enum": ["chill", "groovy", "relax", "story"]},
                "shotlist_path": {"type": "string", "description": "Đường dẫn file kịch bản .md / .json cho chế độ STORY."},
                "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16"]},
                "auto_zoom": {"type": "string", "enum": ["accurate", "fast", "none"]},
                "auto_grade": {"type": "boolean"},
                "color_preset": {"type": "string"},
                "group_by_location": {"type": "boolean"},
                "normalize_audio": {"type": "boolean"},
                "audio_fade": {"type": "boolean"},
                "selected_bins": {"type": "array", "items": {"type": "string"}},
                "selected_audio_paths": {"type": "array", "items": {"type": "string"}},
                "source_dirs": {"type": "array", "items": {"type": "string"}},
                "audio_files": {"type": "array", "items": {"type": "string"}},
                "random_audio": {"type": "boolean"},
                "seed": {"type": "integer"},
            },
        },
    },
    {
        "name": "cc_run_edit_queue",
        "description": "Chạy Khay Edit hàng loạt cho nhiều Timeline/Project CapCut.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "base_params": {"type": "object"},
            },
            "required": ["items"],
        },
    },
    {
        "name": "cc_run_render_queue",
        "description": "Xuất MP4 hàng loạt (1080p/4k) qua CapCut Engine, hỗ trợ Loop Timeline tối đa 12h + Auto-Trim, cắt khoảng lặng 0.15s, trộn Kho SFX Ambient, gắn Logo 4 góc (Auto Safe Margin) và tự xuất YouTube Chapters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"type": "object"}},
                "resolution": {"type": "string", "enum": ["1080p", "4k"]},
                "output_dir": {"type": "string"},
                "output_filename": {"type": "string"},
                "loop_enabled": {"type": "boolean"},
                "loop_target_minutes": {"type": "number", "description": "Thời lượng mong muốn theo phút (tối đa 720 = 12 tiếng)."},
                "loop_auto_trim": {"type": "boolean", "description": "Tự cắt tròn bài hát, không cụt nhạc."},
                "trim_silence": {"type": "boolean", "description": "Tự cắt khoảng lặng 0.15s đầu/cuối bài."},
                "sfx_path": {"type": "string"},
                "sfx_volume": {"type": "number", "description": "Tỷ lệ âm lượng SFX 0.0 - 0.4."},
                "logo_path": {"type": "string"},
                "logo_corner": {"type": "string", "enum": ["top_left", "top_right", "bottom_left", "bottom_right"]},
                "logo_scale_pct": {"type": "number"},
                "logo_opacity": {"type": "number"},
                "base_params": {"type": "object"},
            },
            "required": ["items"],
        },
    },
    {
        "name": "cc_job_status",
        "description": "Xem tiến độ, nhật ký và kết quả tác vụ Edit/Render đang chạy (bao gồm chapters_text và đường dẫn file MP4).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cc_job_control",
        "description": "Tạm dừng/Tiếp tục (pause) hoặc Dừng hẳn (stop) tác vụ Edit/Render đang chạy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["pause", "stop"]},
            },
            "required": ["action"],
        },
    },
    {
        "name": "cc_sfx_library",
        "description": "Quản lý Kho SFX Ambient cục bộ (list / add / remove).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove"]},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Danh sách đường dẫn file SFX khi action=add."},
                "path": {"type": "string", "description": "Đường dẫn file SFX cần xóa khi action=remove."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "cc_recovery_manage",
        "description": "Kiểm tra, tiếp tục chạy (resume) hoặc bỏ qua (dismiss) hàng đợi Render dở dang sau mất điện.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "resume", "dismiss"]},
            },
            "required": ["action"],
        },
    },
    {
        "name": "cc_plan_loop_preview",
        "description": "Tính thử kế hoạch Loop 12h + Auto-Trim, YouTube Chapters và tọa độ Safe Margin Logo 4 góc trước khi bấm render.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "base_video_dur": {"type": "number"},
                "tracks": {"type": "array", "items": {"type": "object"}},
                "target_minutes": {"type": "number"},
                "auto_trim": {"type": "boolean"},
                "logo_path": {"type": "string"},
                "logo_corner": {"type": "string", "enum": ["top_left", "top_right", "bottom_left", "bottom_right"]},
                "resolution": {"type": "string", "enum": ["1080p", "4k"]},
                "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16"]},
            },
        },
    },
    {
        "name": "cc_submit_feedback",
        "description": "Gửi báo lỗi hoặc góp ý 1-chạm kèm mã máy & 30 dòng log về Google Sheet đội Dev.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": ["bug", "feature"]},
                "message": {"type": "string"},
            },
            "required": ["message"],
        },
    },
]

TOOL_HANDLERS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "cc_health": h_health,
    "cc_list_drafts": h_list_drafts,
    "cc_inspect_draft": h_inspect_draft,
    "cc_refresh_timeline": h_refresh_timeline,
    "cc_create_timeline": h_create_timeline,
    "cc_select_timeline": h_select_timeline,
    "cc_run_edit": h_run_edit,
    "cc_run_edit_queue": h_run_edit_queue,
    "cc_run_render_queue": h_run_render_queue,
    "cc_job_status": h_job_status,
    "cc_job_control": h_job_control,
    "cc_sfx_library": h_sfx_library,
    "cc_recovery_manage": h_recovery_manage,
    "cc_plan_loop_preview": h_plan_loop_preview,
    "cc_submit_feedback": h_submit_feedback,
}
