#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hg_editing_reg.py — Phân hệ Đăng ký & Cấp Mã Biên Tập Video (`HGED...`) của HG Media
cho Thợ Dựng — CapCut (Standalone & Enterprise Cloud).

Nguyên lý & Cam kết An toàn:
  1. Trích xuất chuẩn xác 1:1 từ Timeline CapCut (`draft_content.json`) sang hợp đồng `set-export`
     với `editingSoftware = "CPCT"`, quy đổi micro-giây sang giây (`startTime`, `endTime`,
     `inPointTime`, `outPointTime`, `duration`, `resourceType`: `Video` | `Audio` | `Image`).
  2. Chống gọi trùng API Non-Idempotent bằng chữ ký mốc cắt `timeline_signature`:
     - Chữ ký CHỈ phụ thuộc vào danh sách file media và mốc thời gian cắt trên Timeline,
       KHÔNG phụ thuộc vào Preset màu, AutoGrade, Auto-Zoom hay âm lượng.
     - Do đó nếu người dùng sửa Preset màu / AutoGrade trên cùng `Seed` gốc hoặc chuyển Timeline
       từ Khay Edit sang Khay Render mà không cắt sửa lại phân đoạn, hệ thống trả lại ngay mã
       `HGED...` đã cấp (< 1ms) mà KHÔNG gọi tạo bản trùng trên server đối tác!
  3. Hỗ trợ tắt nhanh (`enable_hg_code = False`) -> ngắt 100% kết nối mạng khâu này (`0 ms`).
  4. Tự động Retry tối đa 3 lần (exponential backoff) khi gặp lỗi mạng hoặc HTTP `5xx` / `429`.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from capcut_context import load_draft_json

US_PER_SEC = 1_000_000.0
HG_RESOURCE_CODE_RE = re.compile(r"HG(?:FA|FI|FV|TP|ED)[0-9A-Fa-f]{32}")
HG_ED_SUFFIX_RE = re.compile(r"[_ -]*HGED[0-9A-Fa-f]{32}$")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".wma", ".opus"}

STAGING_DEFAULT_API_BASE = "https://editing-api.hgmedia.dev"
PROD_DEFAULT_API_BASE = "https://bientap-api.hgmedia.app"

# Thông số môi trường Staging Test do đội ngũ HG Media cung cấp để kiểm thử trước khi cắm SSO Production
STAGING_DEFAULT_API_KEY = "ek_dev_9878d6c6f53791f2cd18446bea45c4bb814fd77e12bb3dce"
STAGING_DEFAULT_USER_ID = "fb30d1a8-731f-41a0-a82f-4b259956edb5"

MAX_HG_CACHE_ITEMS = 500
_CACHE_LOCK = threading.RLock()
_HG_MEM_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_LOADED = False

# Hook phục vụ kiểm thử Mock Server nội bộ 100% không tạo dữ liệu rác trên server đối tác:
# Nhận `(url, headers, payload_dict)` -> trả về `(http_status, response_dict)`
CUSTOM_HG_TRANSPORT: Optional[Callable[[str, Dict[str, str], Dict[str, Any]], Tuple[int, Dict[str, Any]]]] = None

# ═════════════════════════════════════════════════════════════════════════════
# CÔNG TẮC TỔNG (FEATURE FLAG) — TẠM VÔ HIỆU HOÁ TỪ BẢN v0.1.6
# ═════════════════════════════════════════════════════════════════════════════
# Toàn bộ mã nguồn lấy Mã Biên Tập HGED được GIỮ NGUYÊN để phát triển tiếp sau này.
# Khi `HG_FEATURE_ENABLED = False`: Khay Edit / Khay Render / API `/api/register_hg_code`
# hoàn toàn KHÔNG gọi server HG Media (0 ms, 0 request), UI ẩn công tắc & nút COPY MÃ.
# Bật lại để phát triển: đổi thành `True` (kèm `HG_CODE_FEATURE_ENABLED = true` trong UI)
# hoặc đặt biến môi trường `THODUNG_ENABLE_HG_CODE=1` trên máy dev.
HG_FEATURE_ENABLED = False


def is_hg_feature_enabled() -> bool:
    """Trả về True chỉ khi chức năng Mã Biên Tập HGED được bật (cờ tổng hoặc biến môi trường dev)."""
    if HG_FEATURE_ENABLED:
        return True
    return (os.environ.get("THODUNG_ENABLE_HG_CODE") or "").strip() in ("1", "true", "yes", "on")


def _resolve_storage_dir() -> Path:
    here = Path(__file__).resolve().parent
    if (here / "bridge_server.py").is_file() or (here / "output_bridge").is_dir():
        d = here / "output_bridge"
    elif (here.parent / "local_bridge" / "bridge_server.py").is_file():
        d = here.parent / "output_bridge"
    else:
        d = here / "output_capcut"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _get_config_file_path() -> Path:
    env_p = (os.environ.get("THODUNG_HG_CONFIG_PATH") or "").strip()
    if env_p:
        return Path(env_p)
    return _resolve_storage_dir() / "hg_editing_config.json"


def _get_cache_file_path() -> Path:
    env_p = (os.environ.get("THODUNG_HG_CACHE_PATH") or "").strip()
    if env_p:
        return Path(env_p)
    return _resolve_storage_dir() / "hg_registration_cache.json"


def load_hg_config() -> Dict[str, Any]:
    """Đọc cấu hình kết nối HG Media (mặc định dùng Staging Test khi chưa cấu hình SSO Production)."""
    cfg: Dict[str, Any] = {
        "env": (os.environ.get("THODUNG_HG_ENV") or "staging").strip().lower(),
        "staging_api_base": STAGING_DEFAULT_API_BASE,
        "prod_api_base": PROD_DEFAULT_API_BASE,
        "staging_api_key": STAGING_DEFAULT_API_KEY,
        "prod_api_key": (os.environ.get("THODUNG_HG_PROD_API_KEY") or "").strip(),
        "user_id": (os.environ.get("THODUNG_HG_USER_ID") or "").strip(),
        "staging_user_id": STAGING_DEFAULT_USER_ID,
    }
    cpath = _get_config_file_path()
    if cpath.is_file():
        try:
            loaded = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                cfg.update({k: v for k, v in loaded.items() if v is not None})
        except Exception:
            pass
    env_mode = str(cfg.get("env") or "staging").strip().lower()
    is_prod = env_mode in ("prod", "production")
    active_base = str(cfg.get("prod_api_base") if is_prod else cfg.get("staging_api_base") or STAGING_DEFAULT_API_BASE).rstrip("/")
    active_key = str(cfg.get("prod_api_key") if is_prod else (cfg.get("staging_api_key") or STAGING_DEFAULT_API_KEY)).strip()
    active_uid = str(cfg.get("user_id") or ("" if is_prod else cfg.get("staging_user_id")) or "").strip()

    cfg["is_production"] = is_prod
    cfg["active_api_base"] = active_base
    cfg["active_api_key"] = active_key
    cfg["active_user_id"] = active_uid
    return cfg


def save_hg_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Lưu cập nhật cấu hình HG Media (`env`, `user_id`, `staging_api_key`, `prod_api_key`...) xuống đĩa."""
    cur = load_hg_config()
    persisted = {
        "env": str(updates.get("env") if "env" in updates else cur.get("env", "staging")).strip().lower(),
        "staging_api_base": str(updates.get("staging_api_base") or cur.get("staging_api_base") or STAGING_DEFAULT_API_BASE).strip(),
        "prod_api_base": str(updates.get("prod_api_base") or cur.get("prod_api_base") or PROD_DEFAULT_API_BASE).strip(),
        "staging_api_key": str(updates.get("staging_api_key") if "staging_api_key" in updates else cur.get("staging_api_key", STAGING_DEFAULT_API_KEY)).strip(),
        "prod_api_key": str(updates.get("prod_api_key") if "prod_api_key" in updates else cur.get("prod_api_key", "")).strip(),
        "user_id": str(updates.get("user_id") if "user_id" in updates else cur.get("user_id", "")).strip(),
        "staging_user_id": str(updates.get("staging_user_id") or cur.get("staging_user_id") or STAGING_DEFAULT_USER_ID).strip(),
    }
    cpath = _get_config_file_path()
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(persisted, indent=2, ensure_ascii=False), encoding="utf-8")
    return load_hg_config()


def _ensure_cache_loaded_unlocked() -> None:
    global _CACHE_LOADED
    if _CACHE_LOADED:
        return
    _CACHE_LOADED = True
    cpath = _get_cache_file_path()
    if not cpath.is_file():
        return
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw, dict):
            items = list(raw.items())[-MAX_HG_CACHE_ITEMS:]
            _HG_MEM_CACHE.clear()
            for k, v in items:
                if isinstance(k, str) and isinstance(v, dict) and v.get("resourceFileId"):
                    _HG_MEM_CACHE[k] = v
    except Exception:
        _HG_MEM_CACHE.clear()


def _get_cached_hged(cache_key: str) -> Optional[Dict[str, Any]]:
    with _CACHE_LOCK:
        _ensure_cache_loaded_unlocked()
        if cache_key not in _HG_MEM_CACHE:
            return None
        val = _HG_MEM_CACHE.pop(cache_key)
        _HG_MEM_CACHE[cache_key] = val
        return dict(val)


def _put_cached_hged(cache_key: str, entry: Dict[str, Any]) -> None:
    with _CACHE_LOCK:
        _ensure_cache_loaded_unlocked()
        if cache_key in _HG_MEM_CACHE:
            _HG_MEM_CACHE.pop(cache_key)
        _HG_MEM_CACHE[cache_key] = dict(entry)
        while len(_HG_MEM_CACHE) > MAX_HG_CACHE_ITEMS:
            oldest = next(iter(_HG_MEM_CACHE))
            _HG_MEM_CACHE.pop(oldest, None)
        cpath = _get_cache_file_path()
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            tmp_p = cpath.with_name(f".{cpath.name}.{os.getpid()}.tmp")
            tmp_p.write_text(json.dumps(_HG_MEM_CACHE, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(str(tmp_p), str(cpath))
        except Exception:
            pass


def reset_hg_cache_for_test() -> None:
    global _CACHE_LOADED
    with _CACHE_LOCK:
        _HG_MEM_CACHE.clear()
        _CACHE_LOADED = False


def _clean_material_filename(mat: Dict[str, Any]) -> str:
    raw_path = str(mat.get("path") or mat.get("file_path") or "").strip()
    if raw_path:
        if raw_path.startswith("##_draftpath_placeholder_") and "##" in raw_path[2:]:
            end_i = raw_path.find("##", 2) + 2
            raw_path = raw_path[end_i:].lstrip("/\\")
        fname = Path(raw_path.replace("\\", "/")).name.strip()
        if fname:
            return fname
    extra = str(mat.get("extra_info") or mat.get("material_name") or mat.get("name") or "").strip()
    return extra or "unknown_media"


def _detect_resource_type(track_type: str, mat: Dict[str, Any], filename: str) -> str:
    ext = Path(filename).suffix.lower()
    mat_type = str(mat.get("type") or "").strip().lower()
    if track_type == "audio" or ext in AUDIO_EXTS or mat_type in ("extract_music", "music", "audio"):
        return "Audio"
    if mat_type == "photo" or ext in IMAGE_EXTS:
        return "Image"
    return "Video"


def extract_hg_export_payload(
    draft_dir: Path,
    timeline_id: Optional[str] = None,
    project_title: str = "",
) -> Tuple[Dict[str, Any], str, Dict[str, Any]]:
    """
    Đọc trực tiếp `draft_content.json` của Timeline CapCut và tạo bộ `(payload, timeline_signature, summary)`
    khớp 100% hợp đồng API `POST /v1/editing/system/set-export` của HG Media (`editingSoftware = "CPCT"`).
    """
    draft = load_draft_json(Path(draft_dir), timeline_id=timeline_id)
    materials = draft.get("materials") or {}

    v_mats: Dict[str, Dict[str, Any]] = {
        str(m["id"]): m for m in (materials.get("videos") or []) if isinstance(m, dict) and m.get("id")
    }
    a_mats: Dict[str, Dict[str, Any]] = {
        str(m["id"]): m for m in (materials.get("audios") or []) if isinstance(m, dict) and m.get("id")
    }

    dtos: List[Dict[str, Any]] = []
    max_end_sec = 0.0
    hg_stock_count = 0
    external_count = 0

    for track in (draft.get("tracks") or []):
        if not isinstance(track, dict):
            continue
        t_type = str(track.get("type") or "").strip().lower()
        if t_type not in ("video", "audio"):
            continue

        for seg in (track.get("segments") or []):
            if not isinstance(seg, dict):
                continue
            mat_id = str(seg.get("material_id") or "")
            mat = v_mats.get(mat_id) if t_type == "video" else a_mats.get(mat_id)
            if mat is None:
                mat = v_mats.get(mat_id) or a_mats.get(mat_id) or {}

            tgt_tr = seg.get("target_timerange") or {}
            src_tr = seg.get("source_timerange") or {}

            tgt_start_us = max(0, int(tgt_tr.get("start") or 0))
            tgt_dur_us = int(tgt_tr.get("duration") or 0)
            if tgt_dur_us <= 0:
                continue

            src_start_us = max(0, int(src_tr.get("start") or 0))
            src_dur_us = int(src_tr.get("duration") or tgt_dur_us)
            if src_dur_us <= 0:
                src_dur_us = tgt_dur_us

            title_str = _clean_material_filename(mat)
            res_type = _detect_resource_type(t_type, mat, title_str)

            start_sec = round(tgt_start_us / US_PER_SEC, 3)
            dur_sec = round(tgt_dur_us / US_PER_SEC, 3)
            end_sec = round((tgt_start_us + tgt_dur_us) / US_PER_SEC, 3)
            in_sec = round(src_start_us / US_PER_SEC, 3)
            out_sec = round((src_start_us + src_dur_us) / US_PER_SEC, 3)

            if dur_sec <= 0.0:
                continue
            if end_sec <= start_sec:
                end_sec = round(start_sec + dur_sec, 3)
            if out_sec <= in_sec:
                out_sec = round(in_sec + dur_sec, 3)

            max_end_sec = max(max_end_sec, end_sec)
            if HG_RESOURCE_CODE_RE.search(title_str):
                hg_stock_count += 1
            else:
                external_count += 1

            dtos.append({
                "title": title_str,
                "startTime": start_sec,
                "endTime": end_sec,
                "inPointTime": in_sec,
                "outPointTime": out_sec,
                "duration": dur_sec,
                "resourceType": res_type,
            })

    if not dtos:
        raise ValueError("Timeline CapCut chưa có phân đoạn Video/Audio nào để đăng ký mã biên tập!")
    if len(dtos) >= 10000:
        dtos = dtos[:9999]

    draft_dur_us = int(draft.get("duration") or 0)
    total_dur_sec = round(max(max_end_sec, draft_dur_us / US_PER_SEC), 3)
    clean_title = (project_title or Path(draft_dir).name or "CapCut_Timeline").strip()[:180]

    payload = {
        "titleProject": clean_title,
        "duration": total_dur_sec,
        "editingSoftware": "CPCT",
        "fileEditingDtos": dtos,
    }

    # Chữ ký mốc cắt KHÔNG phụ thuộc Preset màu / AutoGrade / Auto-Zoom / Volume:
    # Đổi màu trên cùng Seed -> giữ nguyên 100% mã HGED, không bao giờ gọi trùng server đối tác!
    sig_source = json.dumps(
        {
            "sw": "CPCT",
            "dur": round(total_dur_sec, 2),
            "cuts": [
                (
                    d["title"],
                    d["resourceType"],
                    round(d["startTime"], 2),
                    round(d["endTime"], 2),
                    round(d["inPointTime"], 2),
                    round(d["outPointTime"], 2),
                )
                for d in dtos
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    timeline_sig = hashlib.sha256(sig_source.encode("utf-8")).hexdigest()[:24]
    summary = {
        "total_segments": len(dtos),
        "hg_stock_segments": hg_stock_count,
        "external_segments": external_count,
        "duration_sec": total_dur_sec,
        "timeline_signature": timeline_sig,
    }
    return payload, timeline_sig, summary


class _HgIPv4HTTPSConnection(http.client.HTTPSConnection):
    """Ưu tiên kết nối IPv4 trước để tránh nghẽn IPv6 blackhole trên một số mạng ISP Việt Nam."""

    def connect(self) -> None:
        infos = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
        infos.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
        last_err: Optional[OSError] = None
        for af, socktype, proto, _canon, sa in infos:
            s: Optional[socket.socket] = None
            try:
                s = socket.socket(af, socktype, proto)
                s.settimeout(6.0)
                s.connect(sa)
                s.settimeout(float(self.timeout or 20.0))
                self.sock = self._context.wrap_socket(s, server_hostname=self.host)
                return
            except OSError as err:
                last_err = err
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
        if last_err is not None:
            raise last_err
        raise OSError(f"Không thể kết nối tới {self.host}:{self.port}")


class _HgIPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HgIPv4HTTPSConnection, req, context=self._context)


def _post_hg_set_export_with_retry(
    api_base: str,
    api_key: str,
    user_id: str,
    payload: Dict[str, Any],
    timeout_sec: float = 20.0,
    max_retries: int = 3,
) -> Dict[str, Any]:
    qs = urllib.parse.urlencode({"userId": user_id})
    url = f"{api_base.rstrip('/')}/v1/editing/system/set-export?{qs}"
    headers = {
        "X-Api-Key": api_key,
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "Connection": "close",
        "User-Agent": "ThoDung-CapCut/0.1.4",
    }

    if CUSTOM_HG_TRANSPORT is not None:
        attempts_mock = max(1, int(max_retries))
        last_mock_err: Optional[Exception] = None
        for att in range(attempts_mock):
            try:
                st_code, resp_obj = CUSTOM_HG_TRANSPORT(url, headers, payload)
                if st_code == 200 and isinstance(resp_obj, dict) and resp_obj.get("resourceFileId"):
                    return resp_obj
                if st_code == 401:
                    raise PermissionError("Sai hoặc thiếu X-Api-Key của hệ thống HG Media (401).")
                if st_code == 404:
                    raise LookupError(f"Mã nhân sự userId '{user_id}' chưa tồn tại trên SSO của HG Media (404).")
                if st_code == 400:
                    raise ValueError(f"Dữ liệu gửi đăng ký biên tập thiếu trường bắt buộc (400): {resp_obj}")
                if st_code in (429, 500, 502, 503, 504) and att + 1 < attempts_mock:
                    time.sleep(0.05 * (2 ** att))
                    continue
                raise RuntimeError(f"Máy chủ HG Media trả lỗi HTTP {st_code}: {resp_obj}")
            except (TimeoutError, ConnectionError, OSError) as net_e:
                last_mock_err = net_e
                if att + 1 < attempts_mock:
                    time.sleep(0.05 * (2 ** att))
                    continue
                raise RuntimeError(f"Lỗi kết nối máy chủ HG Media sau {attempts_mock} lần thử: {net_e}") from net_e
        raise RuntimeError(f"Không thể đăng ký mã biên tập: {last_mock_err}")

    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ssl_ctx = ssl.create_default_context()
    try:
        import certifi
        ssl_ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass

    attempts = max(1, int(max_retries))
    last_exc: Optional[BaseException] = None

    for attempt_idx in range(attempts):
        opener = urllib.request.build_opener(_HgIPv4HTTPSHandler(context=ssl_ctx))
        req = urllib.request.Request(url, data=raw_bytes, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                txt = resp.read().decode("utf-8", errors="replace")
                data = json.loads(txt) if txt else {}
                if isinstance(data, dict) and data.get("resourceFileId"):
                    return data
                raise RuntimeError(f"Phản hồi từ HG Media không chứa resourceFileId: {txt[:200]}")
        except urllib.error.HTTPError as he:
            last_exc = he
            err_body = ""
            try:
                err_body = he.read().decode("utf-8", errors="replace")[:220]
            except Exception:
                pass
            if he.code == 401:
                raise PermissionError("Sai hoặc thiếu khóa X-Api-Key của HG Media (HTTP 401).") from he
            if he.code == 404:
                raise LookupError(f"Tài khoản userId '{user_id}' chưa tồn tại trên SSO HG Media (HTTP 404).") from he
            if he.code == 400:
                raise ValueError(f"Dữ liệu đăng ký biên tập không hợp lệ (HTTP 400): {err_body}") from he
            if he.code in (429, 500, 502, 503, 504) and attempt_idx + 1 < attempts:
                # Backoff luỹ tiến theo mục 5 của hợp đồng (0.9s -> 1.8s)
                time.sleep(0.9 * (2 ** attempt_idx))
                continue
            raise RuntimeError(f"Máy chủ HG Media trả mã HTTP {he.code}: {err_body}") from he
        except (TimeoutError, socket.timeout, urllib.error.URLError, http.client.HTTPException, ConnectionError, OSError) as net_err:
            last_exc = net_err
            if attempt_idx + 1 < attempts:
                time.sleep(0.9 * (2 ** attempt_idx))
                continue

    raise RuntimeError(f"Không kết nối được tới máy chủ biên tập HG Media sau {attempts} lần thử: {last_exc}") from last_exc


def register_capcut_timeline_hg(
    draft_dir: Path,
    timeline_id: Optional[str] = None,
    project_title: str = "",
    user_id_override: str = "",
    force_new: bool = False,
) -> Dict[str, Any]:
    """
    Đăng ký và lấy mã biên tập `HGED...` cho một Timeline CapCut:
      - Tự kiểm tra cache theo `timeline_signature` trước để chống gọi trùng API Non-Idempotent.
      - Nếu chưa có hoặc Timeline đã cắt sửa khác đi -> gọi `POST /v1/editing/system/set-export` và lưu cache.
    """
    cfg = load_hg_config()
    api_base = str(cfg["active_api_base"])
    api_key = str(cfg["active_api_key"])
    user_id = str(user_id_override or cfg["active_user_id"] or "").strip()

    if not api_key:
        raise ValueError("Chưa cấu hình X-Api-Key cho hệ thống lấy mã biên tập HG Media.")
    if not user_id:
        raise ValueError("Chưa có mã nhân sự HG User ID (ssoSub) để lấy mã biên tập.")

    payload, timeline_sig, summary = extract_hg_export_payload(
        draft_dir=Path(draft_dir),
        timeline_id=timeline_id,
        project_title=project_title,
    )

    cache_key = f"{api_base.lower()}|{user_id.lower()}|{timeline_sig}"
    if not force_new:
        cached = _get_cached_hged(cache_key)
        if cached and cached.get("resourceFileId"):
            return {
                "ok": True,
                "fromCache": True,
                "resourceFileId": str(cached["resourceFileId"]),
                "timelineSignature": timeline_sig,
                "titleProject": payload["titleProject"],
                "summary": summary,
            }

    t0 = time.perf_counter()
    resp = _post_hg_set_export_with_retry(
        api_base=api_base,
        api_key=api_key,
        user_id=user_id,
        payload=payload,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    hged_id = str(resp.get("resourceFileId") or "").strip()

    record = {
        "resourceFileId": hged_id,
        "titleProject": payload["titleProject"],
        "timelineSignature": timeline_sig,
        "createdAt": int(time.time()),
    }
    _put_cached_hged(cache_key, record)

    return {
        "ok": True,
        "fromCache": False,
        "elapsedMs": elapsed_ms,
        "resourceFileId": hged_id,
        "timelineSignature": timeline_sig,
        "titleProject": payload["titleProject"],
        "summary": summary,
    }


def append_hged_to_mp4_path(mp4_path: Path, hged_code: str) -> Path:
    """
    Đổi tên file video MP4 đã kết xuất thành công để gắn hậu tố `_{HGED...}` vào đuôi tên file
    (VD: `Ten_Video.mp4` -> `Ten_Video_HGEDEC6E17DCF578417797D0546F610B65B3.mp4`).
    """
    code = (hged_code or "").strip()
    if not code or not mp4_path.exists():
        return mp4_path

    parent = mp4_path.parent
    ext = mp4_path.suffix or ".mp4"
    clean_stem = HG_ED_SUFFIX_RE.sub("", mp4_path.stem).strip(" _-") or "Video_Render"
    target_stem = f"{clean_stem}_{code}"

    if mp4_path.stem == target_stem:
        return mp4_path

    cand = parent / f"{target_stem}{ext}"
    if cand.exists() and cand.resolve() != mp4_path.resolve():
        for i in range(2, 1000):
            cand_i = parent / f"{target_stem} ({i}){ext}"
            if not cand_i.exists():
                cand = cand_i
                break

    try:
        os.replace(str(mp4_path), str(cand))
        return cand
    except Exception:
        return mp4_path
