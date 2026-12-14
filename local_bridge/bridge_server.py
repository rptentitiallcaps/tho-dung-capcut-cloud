#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bridge_server.py — Local Bridge siêu nhẹ kèm Bảo Mật Khóa Phần Cứng (Hardware-Bound License)
=============================================================================================
Cơ chế xác nhận & bảo mật bản quyền tại máy trạm:
  1. Dấu vân tay máy (`fingerprint`) LUÔN được tính trực tiếp từ phần cứng (`compute_live_machine_fingerprint`)
     ngay tại thời điểm kiểm tra — tuyệt đối không lưu `fingerprint` ra file để chống copy thư mục sang máy khác.
  2. Kích hoạt lần đầu (`POST /api/license_activate`):
     - Nhận chuỗi key người dùng nhập -> chuẩn hoá & băm `SHA-256` (`key_hash`) ngay tại máy khách.
     - Gửi `(key_hash, live_fingerprint)` lên Cloud `/api/cloud/license/activate` (giao dịch nguyên tử Firestore).
     - Nếu thành công, chỉ lưu `key_hash` + `masked_key` vào `.license_local_vault.json`.
  3. Mở lại sau này (`GET /api/license_status`):
     - Đọc `key_hash` đã lưu + tính `live_fingerprint` của máy hiện tại -> đối chiếu trên Firestore:
       + Khớp -> cho phép mở thẳng vào giao diện làm việc.
       + Lệch (bị chép sang máy khác) hoặc chưa kích hoạt -> khóa toàn bộ tác vụ dựng/render và hiện cổng kích hoạt.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

BRIDGE_DIR = Path(__file__).resolve().parent
TRIAL_ROOT = BRIDGE_DIR.parent
FUNCTIONS_DIR = TRIAL_ROOT / "functions"
_BUNDLED_ENGINE_DIR = TRIAL_ROOT / "client_engine"
STANDALONE_DIR = _BUNDLED_ENGINE_DIR if _BUNDLED_ENGINE_DIR.is_dir() else (TRIAL_ROOT.parent / "Tho_Dung_Standalone")

for p_sys in (BRIDGE_DIR, FUNCTIONS_DIR, STANDALONE_DIR):
    if str(p_sys) not in sys.path:
        sys.path.insert(0, str(p_sys))

import build_capcut as bc_mod  # noqa: E402
import thodung_app as td_mod  # noqa: E402
from analyze_music import analyze_deep_house_track  # noqa: E402
from autograde_capcut import extract_video_frame_rgb  # noqa: E402
from capcut_context import (  # noqa: E402
    US_PER_SEC,
    extract_audio_from_draft_meta,
    extract_catalog_from_draft_meta,
    resolve_draft_dir,
)
from core_ip.license_crypto import (  # noqa: E402
    compute_hw_binding_seal,
    hash_license_key,
    is_valid_sha256_hex,
    mask_license_key,
    verify_hw_binding_seal,
)
from hardware_fingerprint import (  # noqa: E402
    compute_live_machine_fingerprint,
    get_device_display_code,
)
from ota_updater import (  # noqa: E402
    download_and_apply_ota_zip,
    is_newer_version,
    read_local_app_version,
)
from plan_cuts import load_source_catalog, print_cut_plan_summary  # noqa: E402

DEFAULT_BRIDGE_PORT = 18936
DEFAULT_CLOUD_API_URL = os.environ.get("THODUNG_CLOUD_API_URL", "http://127.0.0.1:18980/api/cloud")
DEFAULT_VAULT_PATH = TRIAL_ROOT / ".license_local_vault.json"

ACTIVE_CLOUD_API_URL: str = DEFAULT_CLOUD_API_URL
ACTIVE_VAULT_PATH: Path = DEFAULT_VAULT_PATH
# Hook tuỳ chọn cho kiểm thử trực tiếp trong RAM khi môi trường chặn socket
CUSTOM_CLOUD_TRANSPORT: Optional[Callable[[str, str, Dict[str, str], Optional[Dict[str, Any]]], Tuple[int, Dict[str, Any]]]] = None

LATEST_CLOUD_TELEMETRY: Dict[str, Any] = {
    "last_cloud_call_ms": 0.0,
    "last_payload_kb": 0.0,
    "last_license": None,
}
_VAULT_LOCK = threading.Lock()
_THREAD_AUTH_CTX = threading.local()


# ═════════════════════════════════════════════════════════════════════════════
# 1. QUẢN LÝ VAULT BẢN QUYỀN CỤC BỘ & GIAO TIẾP CLOUD LICENSE
# ═════════════════════════════════════════════════════════════════════════════

def read_local_license_vault() -> Dict[str, Any]:
    with _VAULT_LOCK:
        if not ACTIVE_VAULT_PATH.is_file():
            return {}
        try:
            data = json.loads(ACTIVE_VAULT_PATH.read_text(encoding="utf-8", errors="replace"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def write_local_license_vault(key_hash: str, masked_key: str, live_fingerprint: str = "") -> None:
    with _VAULT_LOCK:
        ACTIVE_VAULT_PATH.parent.mkdir(parents=True, exist_ok=True)
        clean_kh = key_hash.strip().lower()
        now_ts = time.time()
        payload: Dict[str, Any] = {
            "key_hash": clean_kh,
            "masked_key": masked_key,
            "saved_at": now_ts,
            "last_verified_at": now_ts,
        }
        if live_fingerprint:
            seal = compute_hw_binding_seal(clean_kh, live_fingerprint)
            if seal:
                payload["hw_seal"] = seal
        ACTIVE_VAULT_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _clear_local_hw_seal_only() -> None:
    """Xóa dấu niêm phong gia hạn tạm thời ngay khi Cloud từ chối bản quyền (403/404)."""
    with _VAULT_LOCK:
        if not ACTIVE_VAULT_PATH.is_file():
            return
        try:
            data = json.loads(ACTIVE_VAULT_PATH.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict) and "hw_seal" in data:
                data.pop("hw_seal", None)
                ACTIVE_VAULT_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


def clear_local_license_vault() -> None:
    with _VAULT_LOCK:
        try:
            if ACTIVE_VAULT_PATH.is_file():
                ACTIVE_VAULT_PATH.unlink()
        except Exception:
            pass


def _make_https_ssl_context():
    import ssl

    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


def _raw_cloud_request(
    method: str,
    endpoint: str,
    payload: Optional[Dict[str, Any]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout_sec: float = 90.0,
) -> Tuple[int, Dict[str, Any], float, float]:
    """Gửi HTTP request tới Cloud API (hoặc qua `CUSTOM_CLOUD_TRANSPORT` trong test) và trả về `(status, json, kb, ms)`."""
    headers: Dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    payload_kb = round(len(raw_bytes) / 1024.0, 2)
    t0 = time.perf_counter()

    if CUSTOM_CLOUD_TRANSPORT is not None:
        code, data = CUSTOM_CLOUD_TRANSPORT(method, f"/api/cloud/{endpoint.lstrip('/')}", headers, payload)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return code, data, payload_kb, elapsed_ms

    url = f"{ACTIVE_CLOUD_API_URL.rstrip('/')}/{endpoint.lstrip('/')}"
    req = urllib.request.Request(
        url,
        data=raw_bytes if method == "POST" else None,
        headers=headers,
        method=method,
    )
    ssl_ctx = _make_https_ssl_context() if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=ssl_ctx) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return resp.status, (json.loads(txt) if txt else {}), payload_kb, elapsed_ms
    except urllib.error.HTTPError as he:
        err_txt = he.read().decode("utf-8", errors="replace")
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        try:
            err_json = json.loads(err_txt)
        except Exception:
            err_json = {"ok": False, "error": err_txt or f"HTTP {he.code}"}
        return he.code, err_json, payload_kb, elapsed_ms
    except Exception as exc:
        err_low = str(exc).lower()
        if "timed out" in err_low or "timeout" in err_low:
            raise TimeoutError(
                "Máy chủ xác thực bản quyền đang phản hồi chậm do đường truyền mạng. Vui lòng thử lại sau vài giây."
            ) from exc
        raise RuntimeError(
            "Không kết nối được tới máy chủ xác thực bản quyền (vui lòng kiểm tra kết nối Internet và thử lại)."
        ) from exc


_GRACE_CACHE_MAX_AGE_SEC = 7 * 86400.0
_BG_REVERIFY_RUNNING = False


def _schedule_background_reverify() -> None:
    global _BG_REVERIFY_RUNNING
    if _BG_REVERIFY_RUNNING:
        return
    _BG_REVERIFY_RUNNING = True

    def _worker() -> None:
        global _BG_REVERIFY_RUNNING
        try:
            time.sleep(18.0)
            live_fp = compute_live_machine_fingerprint()
            vault = read_local_license_vault()
            saved_kh = str(vault.get("key_hash") or "").strip().lower()
            if not saved_kh or not is_valid_sha256_hex(saved_kh):
                return
            st_c, r_j, _, _ = _raw_cloud_request(
                "POST",
                "license/verify",
                payload={"key_hash": saved_kh, "fingerprint": live_fp},
                timeout_sec=45.0,
            )
            if st_c == 200 and r_j.get("ok") and r_j.get("verified"):
                write_local_license_vault(saved_kh, str(vault.get("masked_key") or "TD-****-****-****-****"), live_fp)
            elif st_c in (403, 404):
                _clear_local_hw_seal_only()
        except Exception:
            pass
        finally:
            _BG_REVERIFY_RUNNING = False

    threading.Thread(target=_worker, daemon=True).start()


def check_current_machine_license() -> Dict[str, Any]:
    """
    Kiểm tra trạng thái bản quyền của máy hiện tại khi mở ứng dụng:
      - Luôn tính `live_fp` mới từ phần cứng máy hiện tại.
      - Nếu chưa có `key_hash` trong vault -> báo `UNACTIVATED`.
      - Nếu đã có `key_hash` -> gọi Cloud `/license/verify` (timeout rộng 65s bao trọn retry IPv4).
      - Nếu Cloud trả 403/404 (thu hồi, gỡ máy, chép sang máy khác) -> khóa ngay lập tức & xóa `hw_seal`.
      - Nếu mạng/Google Sheet tạm thời timeout NHƯNG `hw_seal` khớp đúng phần cứng máy chính chủ trong hạn 7 ngày
        -> giữ phiên làm việc mượt mà (`VERIFIED_GRACE_CACHE`) và hậu kiểm ngầm sau 18s.
    """
    live_fp = compute_live_machine_fingerprint()
    dev_code = get_device_display_code(live_fp)
    vault = read_local_license_vault()
    saved_kh = str(vault.get("key_hash") or "").strip().lower()
    masked_k = str(vault.get("masked_key") or "TD-****-****-****-****")
    saved_seal = str(vault.get("hw_seal") or "").strip().lower()
    last_ver_ts = float(vault.get("last_verified_at") or vault.get("saved_at") or 0.0)

    if not saved_kh or not is_valid_sha256_hex(saved_kh):
        return {
            "ok": True,
            "activated": False,
            "code": "UNACTIVATED",
            "device_code": dev_code,
            "message": "Thiết bị chưa kích hoạt bản quyền. Vui lòng nhập License Key để bắt đầu sử dụng.",
        }

    def _can_use_hw_grace() -> bool:
        if not saved_seal:
            return False
        if not verify_hw_binding_seal(saved_kh, live_fp, saved_seal):
            return False
        return (time.time() - last_ver_ts) <= _GRACE_CACHE_MAX_AGE_SEC

    try:
        status_code, resp_json, _, elapsed_ms = _raw_cloud_request(
            "POST",
            "license/verify",
            payload={"key_hash": saved_kh, "fingerprint": live_fp},
            timeout_sec=65.0,
        )
    except (TimeoutError, RuntimeError) as net_exc:
        if _can_use_hw_grace():
            _schedule_background_reverify()
            return {
                "ok": True,
                "activated": True,
                "code": "VERIFIED_GRACE_CACHE",
                "device_code": dev_code,
                "masked_key": masked_k,
                "key_hash": saved_kh,
                "verify_ms": 0.0,
            }
        return {
            "ok": True,
            "activated": False,
            "code": "NETWORK_TIMEOUT",
            "device_code": dev_code,
            "masked_key": masked_k,
            "error": str(net_exc),
        }

    if status_code == 200 and resp_json.get("ok") and resp_json.get("verified"):
        write_local_license_vault(key_hash=saved_kh, masked_key=masked_k, live_fingerprint=live_fp)
        return {
            "ok": True,
            "activated": True,
            "code": "VERIFIED",
            "device_code": dev_code,
            "masked_key": masked_k,
            "key_hash": saved_kh,
            "verify_ms": elapsed_ms,
        }

    if status_code in (500, 502, 503, 504) and _can_use_hw_grace():
        _schedule_background_reverify()
        return {
            "ok": True,
            "activated": True,
            "code": "VERIFIED_GRACE_CACHE",
            "device_code": dev_code,
            "masked_key": masked_k,
            "key_hash": saved_kh,
            "verify_ms": elapsed_ms,
        }

    if status_code in (403, 404):
        _clear_local_hw_seal_only()

    return {
        "ok": True,
        "activated": False,
        "code": str(resp_json.get("code") or "LICENSE_REJECTED"),
        "device_code": dev_code,
        "masked_key": masked_k,
        "error": str(resp_json.get("error") or "Bản quyền không hợp lệ cho thiết bị này!"),
    }


def activate_current_machine_with_key(raw_key: str) -> Tuple[int, Dict[str, Any]]:
    """
    Kích hoạt bản quyền lần đầu trên máy trạm:
      1. Chuẩn hoá & băm `SHA-256` chuỗi key ngay tại máy trạm (`hash_license_key`).
      2. Nếu sai khuôn dạng -> từ chối ngay (`404 KEY_NOT_FOUND`).
      3. Gửi `(key_hash, live_fp)` lên Cloud `/license/activate` (timeout 65s bao trọn retry IPv4).
      4. Nếu khớp và chưa dùng (hoặc đúng máy cũ) -> lưu `key_hash` + `hw_seal` vào vault cục bộ.
    """
    live_fp = compute_live_machine_fingerprint()
    dev_code = get_device_display_code(live_fp)

    key_hash = hash_license_key(raw_key)
    if not key_hash:
        return 404, {
            "ok": False,
            "activated": False,
            "code": "KEY_NOT_FOUND",
            "device_code": dev_code,
            "error": "Key bản quyền không đúng định dạng hoặc không tồn tại!",
        }

    status_code, resp_json, _, elapsed_ms = _raw_cloud_request(
        "POST",
        "license/activate",
        payload={"key_hash": key_hash, "fingerprint": live_fp},
        timeout_sec=65.0,
    )
    if status_code == 200 and resp_json.get("ok") and resp_json.get("activated"):
        masked = mask_license_key(raw_key)
        write_local_license_vault(key_hash=key_hash, masked_key=masked, live_fingerprint=live_fp)
        return 200, {
            "ok": True,
            "activated": True,
            "firstTime": bool(resp_json.get("firstTime", True)),
            "code": "ACTIVATED",
            "device_code": dev_code,
            "masked_key": masked,
            "key_hash": key_hash,
            "activate_ms": elapsed_ms,
        }

    return status_code, {
        "ok": False,
        "activated": False,
        "code": str(resp_json.get("code") or "ACTIVATION_FAILED"),
        "device_code": dev_code,
        "error": str(resp_json.get("error") or "Không thể kích hoạt Key bản quyền này!"),
    }


def _require_verified_license_headers(auth_token_fallback: str = "") -> Dict[str, str]:
    """Lấy bộ Header xác thực phần cứng bắt buộc (`X-License-Key-Hash` + `X-Machine-Fingerprint`) cho mọi lệnh dựng."""
    lic_state = check_current_machine_license()
    if not lic_state.get("activated"):
        err_msg = lic_state.get("error") or lic_state.get("message") or "Thiết bị chưa được kích hoạt bản quyền!"
        raise RuntimeError(f"[KHÓA BẢN QUYỀN] {err_msg}")

    live_fp = compute_live_machine_fingerprint()
    saved_kh = str(lic_state["key_hash"])
    hdrs = {
        "X-License-Key-Hash": saved_kh,
        "X-Machine-Fingerprint": live_fp,
    }
    vault = read_local_license_vault()
    saved_seal = str(vault.get("hw_seal") or "").strip().lower()
    if saved_seal and verify_hw_binding_seal(saved_kh, live_fp, saved_seal):
        hdrs["X-Local-Hw-Seal"] = saved_seal
    if auth_token_fallback:
        hdrs["Authorization"] = (
            auth_token_fallback if auth_token_fallback.lower().startswith("bearer ") else f"Bearer {auth_token_fallback}"
        )
    return hdrs


def _call_firebase_cloud_api(
    endpoint: str,
    payload: Dict[str, Any],
    auth_headers: Dict[str, str],
    timeout_sec: float = 90.0,
) -> Tuple[Dict[str, Any], float, float]:
    status_code, data, payload_kb, elapsed_ms = _raw_cloud_request(
        "POST",
        endpoint,
        payload=payload,
        extra_headers=auth_headers,
        timeout_sec=timeout_sec,
    )
    if status_code != 200 or not data.get("ok", False):
        raise RuntimeError(f"[Thợ Dựng Cloud {status_code}] {data.get('error') or 'Từ chối thực thi từ hệ thống bản quyền.'}")

    LATEST_CLOUD_TELEMETRY["last_cloud_call_ms"] = elapsed_ms
    LATEST_CLOUD_TELEMETRY["last_payload_kb"] = payload_kb
    if data.get("license"):
        LATEST_CLOUD_TELEMETRY["last_license"] = data["license"]
    return data, payload_kb, elapsed_ms


# ═════════════════════════════════════════════════════════════════════════════
# 2. PIPELINE HYBRID CLOUD (CUT PLANNER + AUTOGRADE V2 TRÊN FIREBASE)
# ═════════════════════════════════════════════════════════════════════════════

def _encode_rgb_samples_b64(rgb_01: Optional[np.ndarray], max_pixels: int = 2400) -> str:
    if rgb_01 is None or len(rgb_01) == 0:
        return ""
    n = len(rgb_01)
    sub = rgb_01[np.linspace(0, n - 1, max_pixels, dtype=np.int64)] if n > max_pixels else rgb_01
    arr_u8 = np.clip(np.rint(sub * 255.0), 0, 255).astype(np.uint8)
    return base64.b64encode(arr_u8.tobytes()).decode("ascii")


def _cloud_apply_color_and_lut_adjustment_layer(
    draft_dict: Dict[str, Any],
    lut_path: Optional[str] = None,
    lut_intensity: float = 1.0,
    color_preset: str = "default_clean",
    auto_grade: bool = True,
) -> Dict[str, Any]:
    preset_key = (color_preset or "default_clean").strip().lower()
    has_preset = preset_key not in ("none", "default_clean", "auto_grade")
    should_grade = bool(auto_grade or has_preset)

    materials = draft_dict.setdefault("materials", {})
    eff_cache_dir, lumi_hub_dir = bc_mod._resolve_capcut_lumihub_paths(draft_dict)

    removed_ids = set()
    clean_effects = []
    for e in materials.get("effects") or []:
        if isinstance(e, dict) and (
            str(e.get("resource_id") or "") == "7501974767453474064"
            or str(e.get("category_id") or "") in ("adjust", "lut")
            or str(e.get("type") or "") in (
                "adjust", "lut", "brightness", "contrast", "saturation", "sharpen",
                "shadow", "white", "black", "temperature", "tone", "vignetting",
            )
        ):
            if e.get("id"):
                removed_ids.add(str(e["id"]))
        else:
            clean_effects.append(e)
    materials["effects"] = clean_effects

    clean_hsl = []
    for h in materials.get("hsl") or []:
        if isinstance(h, dict) and str(h.get("resource_id") or "") == "7501974767453474064":
            if h.get("id"):
                removed_ids.add(str(h["id"]))
        else:
            clean_hsl.append(h)
    materials["hsl"] = clean_hsl

    v_tracks = [t for t in draft_dict.get("tracks", []) if t.get("type") == "video"]
    for vt in v_tracks:
        for seg in vt.get("segments", []):
            if removed_ids and seg.get("extra_material_refs"):
                seg["extra_material_refs"] = [r for r in seg["extra_material_refs"] if str(r) not in removed_ids]
            if not should_grade:
                seg["enable_adjust"] = False
                seg["enable_lut"] = False

    cfg = draft_dict.setdefault("config", {})
    if not should_grade:
        cfg.pop("thodung_color_grading", None)
        return {
            "adjustment_layer_applied": False,
            "auto_grade": False,
            "color_preset": preset_key,
            "lut_applied": False,
            "lut_name": "",
        }

    vid_path_by_id: Dict[str, str] = {}
    for vm in materials.get("videos", []):
        if isinstance(vm, dict) and vm.get("id") and vm.get("path"):
            vid_path_by_id[str(vm["id"])] = str(vm["path"])

    intro_seg_ids = {str(x) for x in (cfg.get("channel_intro_segment_ids") or []) if x}
    unique_vpaths: List[str] = []
    vpath_window_by_path: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
    seen_vp = set()
    for vt in v_tracks:
        for seg in vt.get("segments", []):
            if str(seg.get("id") or "") in intro_seg_ids:
                continue
            seg_mid = str(seg.get("material_id") or "")
            vp = vid_path_by_id.get(seg_mid, "")
            if vp and vp not in seen_vp:
                seen_vp.add(vp)
                unique_vpaths.append(vp)
                src_tr = seg.get("source_timerange") or {}
                st_u = int(src_tr.get("start") or 0)
                du_u = int(src_tr.get("duration") or 0)
                if du_u > 500_000:
                    vpath_window_by_path[vp] = (float(st_u) / US_PER_SEC, float(st_u + du_u) / US_PER_SEC)
                else:
                    vpath_window_by_path[vp] = (None, None)

    motion_fallback_by_path: Dict[str, Dict[str, float]] = {}
    for cand_mc in (TRIAL_ROOT / "output_bridge" / "motion_cache.json", STANDALONE_DIR / "output_capcut" / "motion_cache.json"):
        if cand_mc.is_file():
            try:
                mc_raw = json.loads(cand_mc.read_text(encoding="utf-8", errors="replace"))
                if isinstance(mc_raw, dict):
                    for k_mc, v_mc in mc_raw.items():
                        if isinstance(v_mc, dict):
                            motion_fallback_by_path[os.path.normpath(k_mc).lower()] = v_mc
            except Exception:
                pass

    clips_payload: List[Dict[str, Any]] = []
    if unique_vpaths:
        import concurrent.futures

        def _sample_one(vp_item: str) -> Dict[str, Any]:
            st_s, ed_s = vpath_window_by_path.get(vp_item, (None, None))
            rgb_arr = extract_video_frame_rgb(
                vp_item,
                target_samples=12000,
                num_frames=5,
                start_sec=st_s,
                end_sec=ed_s,
            ) if auto_grade else None
            b64 = _encode_rgb_samples_b64(rgb_arr, max_pixels=2400) if rgb_arr is not None else ""
            fb_st = motion_fallback_by_path.get(os.path.normpath(vp_item).lower()) or {}
            return {
                "clip_key": vp_item,
                "video_name": Path(vp_item).name,
                "rgb_b64": b64,
                "frames_sampled": 5,
                "fallback_stats": fb_st,
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(unique_vpaths))) as ex:
            clips_payload = list(ex.map(_sample_one, unique_vpaths))
        try:
            from media_cache import flush_media_cache
            flush_media_cache()
        except Exception:
            pass

    auth_hdrs = getattr(_THREAD_AUTH_CTX, "headers", None) or _require_verified_license_headers()
    print(f"    [THỢ DỰNG CLOUD] Đang tính toán AutoGrade v2 cho {len(clips_payload)} cảnh...")
    cloud_resp, payload_kb, cloud_ms = _call_firebase_cloud_api(
        "solve_autograde",
        {
            "clips": clips_payload,
            "auto_grade": bool(auto_grade),
            "color_preset": preset_key,
            "lut_intensity": float(lut_intensity),
            "day_shadow_floor": 128,
            "night_shadow_floor": 64,
            "highlight_ceil": 960,
        },
        auth_headers=auth_hdrs,
    )
    print(f"    [THỢ DỰNG CLOUD] Đã giải xong công thức LumiHub + HSL ({payload_kb} KB | {cloud_ms} ms)!")

    grades_map: Dict[str, Dict[str, Any]] = cloud_resp.get("grades") or {}
    effects_list = materials.setdefault("effects", [])
    hsl_list = materials.setdefault("hsl", [])
    graded_segments_count = 0
    reports_summary: List[Dict[str, Any]] = []

    for vt in v_tracks:
        for seg in vt.get("segments", []):
            if str(seg.get("id") or "") in intro_seg_ids:
                seg["enable_adjust"] = False
                seg["enable_lut"] = False
                continue
            seg_mid = str(seg.get("material_id") or "")
            seg_vpath = vid_path_by_id.get(seg_mid, "")
            g_entry = grades_map.get(seg_vpath) or {}
            lh = g_entry.get("lumihub") or {
                "brightness": 0.0, "contrast": 0.0, "saturation": 0.0, "sharpen": 0.0,
                "shadow": 0.0, "white": 0.0, "black": 0.0, "temperature": 0.0, "tone": 0.0,
            }
            seg_hsl_items = g_entry.get("hsl") or []
            if g_entry.get("report"):
                reports_summary.append({"segment_id": str(seg.get("id") or ""), **g_entry["report"]})

            lumi_specs = [
                ("brightness", "v2", float(lh.get("brightness", 0.0))),
                ("contrast", "v3", float(lh.get("contrast", 0.0))),
                ("saturation", "v1", float(lh.get("saturation", 0.0))),
                ("sharpen", "v1", float(lh.get("sharpen", 0.0))),
                ("shadow", "v3", float(lh.get("shadow", 0.0))),
                ("white", "", float(lh.get("white", 0.0))),
                ("black", "", float(lh.get("black", 0.0))),
                ("temperature", "v3", float(lh.get("temperature", 0.0))),
                ("tone", "v3", float(lh.get("tone", 0.0))),
                ("vignetting", "v1", 0.0),
            ]

            seg_refs = list(seg.get("extra_material_refs") or [])
            for t_name, ver_str, val_num in lumi_specs:
                eff_id = uuid.uuid4().hex.upper()
                effects_list.append({
                    "adjust_params": [],
                    "algorithm_artifact_path": "",
                    "apply_target_type": 0,
                    "bloom_params": None,
                    "category_id": "",
                    "category_name": "",
                    "color_match_info": {
                        "source_feature_path": "",
                        "PF_feature_path": "",
                        "target_feature_path": "",
                        "target_image_path": "",
                    },
                    "Counter_info": "",
                    "data": "",
                    "description": "",
                    "effect_id": "7501974767453474064",
                    "enable_skin_tone_correction": False,
                    "exclusion_group": [],
                    "face_adjust_params": [],
                    "formula_id": "",
                    "id": eff_id,
                    "intensity_key": "",
                    "is_toning_v2": True,
                    "lumi_hub_path": lumi_hub_dir,
                    "lut_path": "",
                    "name": "",
                    "panel": "",
                    "path": eff_cache_dir,
                    "platform": "all",
                    "request_id": "20260405092044D4DC1DB90A2E45800368",
                    "resource_id": "7501974767453474064",
                    "source_platform": 1,
                    "sub_type": "none",
                    "time_range": None,
                    "track_type": " None",
                    "type": t_name,
                    "value": val_num,
                    "version": ver_str,
                })
                seg_refs.append(eff_id)

            for idx_h, hsl_cfg in enumerate(seg_hsl_items):
                h_id = uuid.uuid4().hex.upper()
                hsl_list.append({
                    "id": h_id,
                    "constant_material_id": uuid.uuid4().hex.upper(),
                    "hsl_color_type": int(hsl_cfg.get("type", 1)),
                    "hue": int(hsl_cfg.get("h", 0)),
                    "saturation": int(hsl_cfg.get("s", 0)),
                    "lightness": int(hsl_cfg.get("l", 0)),
                    "interacting": bool(idx_h == 0),
                    "version": "1",
                    "path": eff_cache_dir,
                    "type": "hsl",
                    "lumi_hub_path": lumi_hub_dir,
                    "custom_color": str(hsl_cfg.get("color") or "#FFE64444"),
                    "resource_id": "7501974767453474064",
                    "source_platform": 1,
                })
                seg_refs.append(h_id)

            seg["extra_material_refs"] = seg_refs
            seg["enable_adjust"] = True
            seg["enable_lut"] = True
            seg["enable_color_curves"] = True
            seg["enable_color_wheels"] = True
            seg["hdr_settings"] = {"intensity": 1.0, "mode": 1, "nits": 1000}
            seg["render_index"] = 11000
            graded_segments_count += 1

    cfg["thodung_color_grading"] = {
        "solved_by": "thodung_cloud_engine_v1",
        "auto_grade": bool(auto_grade),
        "color_preset": preset_key,
        "lut_applied": bool(auto_grade),
        "lut_path": "",
        "lut_name": "LUTTEST10.cube (Cloud Baked)" if auto_grade else "",
        "lut_intensity": round(float(lut_intensity), 2) if auto_grade else 0.0,
        "day_range_limiter": "128-960",
        "autograde_clips_count": len(reports_summary),
        "autograde_clips": reports_summary,
    }
    return {
        "adjustment_layer_applied": True,
        "graded_segments": graded_segments_count,
        "auto_grade": bool(auto_grade),
        "color_preset": preset_key,
        "lut_applied": bool(auto_grade),
        "lut_name": "LUTTEST10.cube (Cloud Baked)" if auto_grade else "",
        "cloud_autograde_ms": cloud_ms,
        "cloud_autograde_kb": payload_kb,
    }


def _execute_edit_job_via_firebase_cloud(
    params: Dict[str, Any],
    auto_reload_override: Optional[bool] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    # Bắt buộc xác thực Key + Fingerprint phần cứng trước khi thực thi bất kỳ tác vụ nào
    auth_tok = str(params.get("_firebase_token") or "").strip()
    verified_hdrs = _require_verified_license_headers(auth_token_fallback=auth_tok)
    _THREAD_AUTH_CTX.headers = verified_hdrs

    work_root = TRIAL_ROOT / "output_bridge"
    work_root.mkdir(parents=True, exist_ok=True)

    workflow_mode = (params.get("workflow_mode") or "in_project").strip().lower()
    style = (params.get("style") or "chill_relax").strip().lower()
    shotlist_path = str(params.get("shotlist_path") or "").strip()
    cross_dissolve = (params.get("cross_dissolve") or "auto").strip().lower()
    dissolve_dur = params.get("dissolve_duration")
    dissolve_dur_sec = float(dissolve_dur) if dissolve_dur not in (None, "", "auto") else None
    auto_zoom = (params.get("auto_zoom") or "static_only").strip().lower()
    zoom_easing = (params.get("zoom_easing") or "ease_in_out").strip().lower()
    aspect_ratio = (params.get("aspect_ratio") or "16:9").strip()
    auto_grade = bool(params.get("auto_grade", True))
    color_preset = (params.get("color_preset") or "default_clean").strip().lower()
    lut_path = (params.get("lut_path") or "").strip() or None
    lut_intensity = float(params.get("lut_intensity") if params.get("lut_intensity") is not None else 1.0)
    normalize_audio = bool(params.get("normalize_audio", True))
    audio_fade = bool(params.get("audio_fade", True))
    audio_fade_in_sec = float(params.get("audio_fade_in", 1.5)) if audio_fade else 0.0
    audio_fade_out_sec = float(params.get("audio_fade_out", 2.5)) if audio_fade else 0.0
    group_by_location = params.get("group_by_location")
    if isinstance(group_by_location, str):
        group_by_location = None if group_by_location == "auto" else (group_by_location.lower() == "true")
    auto_reload = bool(params.get("auto_reload", True)) if auto_reload_override is None else bool(auto_reload_override)
    auto_minimize = bool(params.get("auto_minimize", False))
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
    trim_ratio = float(params.get("trim_ratio") or 0.15)
    handle_in = float(params.get("handle_in") or 1.0)
    handle_out = float(params.get("handle_out") or 1.0)
    avoid_repeat = int(params.get("avoid_repeat") or 4)
    seed = int(params.get("seed") or random.randint(100, 9999))
    preserve_seed = bool(params.get("preserve_seed", False))
    fixed_bpm = float(params["fixed_bpm"]) if params.get("fixed_bpm") else None

    draft_name = (params.get("draft_name") or "").strip() or None
    draft_dir_str = (params.get("draft_dir") or "").strip() or None
    timeline_id = (params.get("timeline_id") or "").strip() or None
    create_new_timeline = bool(params.get("create_new_timeline", False)) or (timeline_id == "__NEW__")
    if timeline_id == "__NEW__":
        timeline_id = None
    new_timeline_name = (params.get("new_timeline_name") or "").strip() or None
    selected_bins = params.get("selected_bins")
    selected_audio_paths = params.get("selected_audio_paths")
    audio_order_mode = (params.get("audio_order_mode") or "timeline").strip().lower()
    random_audio = bool(params.get("random_audio", False)) or (audio_order_mode == "random")

    extra_source_dirs = [s for s in (params.get("source_dirs") or []) if s and os.path.isdir(s)]
    if intro_source_a:
        for af in source_a_folders:
            if os.path.isdir(af) and af not in extra_source_dirs:
                extra_source_dirs.append(af)
    audio_files = [a for a in (params.get("audio_files") or []) if a and os.path.isfile(a)]

    td_mod._check_job_control()
    genre_prof = "relax_wave" if style in ("relax", "wave_relax", "classical_relax") else "deep_house"
    fps = float(bc_mod.TIMELINE_SPEC["fps"])

    if workflow_mode == "in_project":
        target_p = resolve_draft_dir(draft_dir=draft_dir_str, draft_name=draft_name)
        print(f">>> [1/4 LOCAL BRIDGE] Quét Project CapCut '{target_p.name}' trên máy trạm...")
        meta_cat = extract_catalog_from_draft_meta(target_p, min_duration=1.5, default_fps=fps)
        pc_cat = load_source_catalog(source_dirs=extra_source_dirs, min_duration=1.5) if extra_source_dirs else []
        norm_intro_low = os.path.normpath(raw_channel_intro_video).lower() if raw_channel_intro_video else ""
        dedup_map: Dict[str, Dict[str, Any]] = {}
        # Ưu tiên metadata ổn định từ `pc_cat` trước để lần dựng 1 & lần SỬA giữ Seed có thứ tự catalog khớp 100%
        for item_c in list(pc_cat) + list(meta_cat):
            fp_raw = str(item_c.get("file_path") or "").strip()
            if not fp_raw:
                continue
            fp_low = os.path.normpath(fp_raw).lower()
            if norm_intro_low and fp_low == norm_intro_low:
                continue
            if str(item_c.get("bin_name") or item_c.get("relative_folder") or "").strip().lower() == "channel_intro":
                continue
            if fp_low not in dedup_map:
                dedup_map[fp_low] = item_c
        catalog = list(dedup_map.values())
        if isinstance(selected_bins, list) and len(selected_bins) > 0:
            allowed_bins = {str(b).strip() for b in selected_bins if str(b).strip()}
            if intro_source_a:
                for af in source_a_folders:
                    allowed_bins.add(Path(af).name if os.path.isdir(af) else af)
            allowed_bins_low = {b.lower() for b in allowed_bins}
            catalog = [
                c for c in catalog
                if (not c.get("from_capcut_meta"))
                or ((c.get("bin_name") or c.get("relative_folder") or "Root") in allowed_bins)
                or (str(c.get("bin_name") or c.get("relative_folder") or "Root").strip().lower() in allowed_bins_low)
                or (Path(str(c.get("file_path") or "")).parent.name.strip().lower() in allowed_bins_low)
            ]
        if not catalog:
            raise RuntimeError("Project chưa có Video Source! Hãy thêm video vào CapCut hoặc bấm '+ THÊM FOLDER'.")

        if isinstance(selected_audio_paths, list) and len(selected_audio_paths) > 0:
            valid_sel = [p for p in selected_audio_paths if p and os.path.isfile(p)]
            if valid_sel:
                if audio_order_mode == "timeline" and not random_audio:
                    try:
                        from capcut_context import extract_audio_from_draft, load_draft_json

                        tl_draft = load_draft_json(target_p, timeline_id=timeline_id)
                        tl_auds = extract_audio_from_draft(tl_draft, timeline_fps=fps, draft_dir=None)
                        tl_pos = {
                            os.path.normpath(a.get("file_path") or "").lower(): idx_t
                            for idx_t, a in enumerate(tl_auds)
                            if a.get("file_path")
                        }
                        if tl_pos:
                            valid_sel.sort(key=lambda p: (0, tl_pos[os.path.normpath(p).lower()]) if os.path.normpath(p).lower() in tl_pos else (1, 0))
                    except Exception:
                        pass
                audio_files = valid_sel
        if not audio_files:
            meta_aud = extract_audio_from_draft_meta(target_p, timeline_fps=fps)
            audio_files = [a["file_path"] for a in meta_aud if a.get("file_path") and os.path.isfile(a["file_path"])]
        if not audio_files:
            raise RuntimeError("Project chưa có file nhạc Audio (.mp3/.wav)! Hãy thêm bài nhạc vào Project hoặc chọn từ PC.")
        into_existing = True
        target_existing_dir: Optional[Path] = target_p
    else:
        print(">>> [1/4 LOCAL BRIDGE] Quét kho Video Source 4K & File Nhạc trên máy trạm...")
        catalog = load_source_catalog(source_dirs=extra_source_dirs, min_duration=1.5) if extra_source_dirs else []
        target_existing_dir = None
        if draft_dir_str:
            cand_d = Path(draft_dir_str)
            if cand_d.exists():
                target_existing_dir = cand_d
        if target_existing_dir and not reset_draft and not catalog:
            catalog.extend(extract_catalog_from_draft_meta(target_existing_dir, min_duration=1.5, default_fps=fps))
        if not catalog:
            raise RuntimeError("Chưa có kho Video Source nào! Hãy bấm '+ THÊM FOLDER' để chọn thư mục Video Source.")
        if isinstance(selected_audio_paths, list) and len(selected_audio_paths) > 0:
            valid_sel = [p for p in selected_audio_paths if p and os.path.isfile(p)]
            if valid_sel:
                audio_files = valid_sel
        if not audio_files and target_existing_dir:
            meta_aud = extract_audio_from_draft_meta(target_existing_dir, timeline_fps=fps)
            audio_files = [a["file_path"] for a in meta_aud if a.get("file_path") and os.path.isfile(a["file_path"])]
        if not audio_files:
            raise RuntimeError("Chưa chọn file nhạc Audio! Hãy bấm '+ CHỌN FILE NHẠC' từ máy tính.")
        into_existing = bool(target_existing_dir is not None)

    if random_audio and len(audio_files) > 1:
        random.Random().shuffle(audio_files)

    segments: List[Dict[str, Any]] = []
    rec_offset_frames = 0
    for idx, audio_path in enumerate(audio_files):
        td_mod._check_job_control()
        print(f">>> [2/4 LOCAL BRIDGE] Phân tích nhịp ({genre_prof}) bài {idx + 1}/{len(audio_files)}: {Path(audio_path).name}...")
        md = analyze_deep_house_track(audio_path, fixed_bpm=fixed_bpm, genre_profile=genre_prof)
        dur_frames = int(round(float(md["duration"]) * fps))
        segments.append({
            "music_data": md,
            "record_offset_frames": rec_offset_frames,
            "duration_frames": dur_frames,
            "label": Path(audio_path).name,
            "audio_media_id": "",
        })
        rec_offset_frames += dur_frames

    td_mod._check_job_control()
    if style == "story" or (shotlist_path and os.path.isfile(shotlist_path)):
        from plan_timeline import plan_from_context as _plan_story_ctx
        print(f">>> [3/4 THỢ DỰNG CLOUD] Đang lập kịch bản kể chuyện STORY ({len(catalog)} clips)...")
        story_ctx = {
            "timeline": {
                "name": draft_name or (target_existing_dir.name if target_existing_dir else "CapCut Cloud Story"),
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
        plan = _plan_story_ctx(story_ctx, style="story", seed=seed, shotlist_path=shotlist_path)
        print(f"    [THỢ DỰNG CLOUD] Đã giải xong {len(plan.get('cuts', []))} cú cắt STORY!")
    else:
        print(f">>> [3/4 THỢ DỰNG CLOUD] Xác thực Fingerprint & lập kịch bản cắt cảnh ({len(catalog)} clips)...")
        cloud_plan_resp, plan_kb, plan_ms = _call_firebase_cloud_api(
            "plan_cuts",
            {
                "project_name": draft_name or (target_existing_dir.name if target_existing_dir else "CapCut Cloud Project"),
                "segments": segments,
                "catalog": catalog,
                "timeline_fps": fps,
                "style": style,
                "color_preset": color_preset,
                "handle_in_sec": handle_in,
                "handle_out_sec": handle_out,
                "avoid_repeat_window": avoid_repeat,
                "seed": seed,
                "preserve_seed": preserve_seed,
                "trim_ratio": trim_ratio,
                "group_by_location": group_by_location,
                "cross_dissolve": cross_dissolve,
                "dissolve_duration_sec": dissolve_dur_sec,
                "intro_source_a": intro_source_a,
                "source_a_folders": source_a_folders,
            },
            auth_headers=verified_hdrs,
        )
        plan = cloud_plan_resp["plan"]
        print(f"    [THỢ DỰNG CLOUD] Đã giải xong {plan.get('total_cuts', 0)} cú cắt ({plan_kb} KB | {plan_ms} ms)!")
    print_cut_plan_summary(plan, preview=10)

    td_mod._check_job_control()
    print(">>> [4/4 LOCAL BRIDGE] Ghi Timeline CapCut 4K & áp màu LumiHub...")

    orig_color_fn = bc_mod.apply_color_and_lut_adjustment_layer
    bc_mod.apply_color_and_lut_adjustment_layer = _cloud_apply_color_and_lut_adjustment_layer
    try:
        rep = bc_mod.build_capcut_from_plan(
            plan,
            into_draft=into_existing,
            draft_dir=str(target_existing_dir) if target_existing_dir else draft_dir_str,
            draft_name=draft_name,
            width=bc_mod.TIMELINE_SPEC["width"],
            height=bc_mod.TIMELINE_SPEC["height"],
            fps=bc_mod.TIMELINE_SPEC["fps"],
            mismatch=bc_mod.TIMELINE_SPEC["mismatch"],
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
    finally:
        bc_mod.apply_color_and_lut_adjustment_layer = orig_color_fn

    rep["cloud_plan_ms"] = plan_ms
    rep["cloud_plan_kb"] = plan_kb
    (work_root / "cut_list.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    (work_root / "build_capcut_report.json").write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
    return plan, rep, seed


td_mod._execute_edit_job = _execute_edit_job_via_firebase_cloud


# ═════════════════════════════════════════════════════════════════════════════
# 3. HTTP HANDLER CHO LOCAL BRIDGE (CORS + LICENSE ENDPOINTS + EXECUTION GATE)
# ═════════════════════════════════════════════════════════════════════════════

class FirebaseBridgeRequestHandler(td_mod.ThoDungRequestHandler):
    def _get_cors_origin(self) -> str:
        origin = self.headers.get("Origin") or ""
        if origin and (
            origin.endswith(".web.app")
            or origin.endswith(".firebaseapp.com")
            or "localhost" in origin
            or "127.0.0.1" in origin
        ):
            return origin
        return "*"

    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", self._get_cors_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Firebase-Token, X-License-Key-Hash, X-Machine-Fingerprint",
        )
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Vary", "Origin")
        super().end_headers()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.end_headers()

    def _read_json_body(self) -> Dict[str, Any]:
        body = super()._read_json_body()
        auth_hdr = self.headers.get("Authorization") or self.headers.get("X-Firebase-Token") or ""
        if auth_hdr and "_firebase_token" not in body:
            body["_firebase_token"] = auth_hdr
        if isinstance(body.get("base_params"), dict) and auth_hdr:
            body["base_params"]["_firebase_token"] = auth_hdr
        return body

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/bridge_info":
            td_mod.LAST_PING_TIME = time.time()
            live_fp = compute_live_machine_fingerprint()
            ver_info = read_local_app_version(TRIAL_ROOT)
            self._send_json({
                "ok": True,
                "bridge": "thodung-capcut-local-bridge",
                "version": ver_info["version"],
                "release_name": ver_info["release_name"],
                "cloud_api_url": ACTIVE_CLOUD_API_URL,
                "device_code": get_device_display_code(live_fp),
                "telemetry": LATEST_CLOUD_TELEMETRY,
            })
            return

        if parsed.path == "/api/update_check":
            td_mod.LAST_PING_TIME = time.time()
            ver_info = read_local_app_version(TRIAL_ROOT)
            cur_ver = ver_info["version"]
            qs = urllib.parse.parse_qs(parsed.query)
            force_chk = (qs.get("force") or [""])[0] in ("1", "true", "yes")
            req_hdrs = {"X-Force-Update-Check": "1"} if force_chk else {}
            try:
                st_code, upd_json, _, _ = _raw_cloud_request("GET", "update_info", extra_headers=req_hdrs, timeout_sec=35.0)
                app_upd = (upd_json.get("appUpdate") if st_code == 200 and isinstance(upd_json, dict) else None) or {}
                latest_ver = str(app_upd.get("latestVersion") or cur_ver).strip()
                zip_url = str(app_upd.get("updateZipUrl") or "").strip()
                has_upd = bool(zip_url and is_newer_version(latest_ver, cur_ver))
                self._send_json({
                    "ok": True,
                    "currentVersion": cur_ver,
                    "releaseName": ver_info["release_name"],
                    "latestVersion": latest_ver,
                    "hasUpdate": has_upd,
                    "forceUpdate": bool(app_upd.get("forceUpdate", False)) and has_upd,
                    "releaseNotes": str(app_upd.get("releaseNotes") or "").strip(),
                    "hasSha256": bool(app_upd.get("updateSha256")),
                })
            except Exception as exc:
                self._send_json({
                    "ok": True,
                    "currentVersion": cur_ver,
                    "releaseName": ver_info["release_name"],
                    "latestVersion": cur_ver,
                    "hasUpdate": False,
                    "forceUpdate": False,
                    "releaseNotes": "",
                    "warning": str(exc),
                })
            return

        if parsed.path == "/api/license_status":
            td_mod.LAST_PING_TIME = time.time()
            try:
                lic_info = check_current_machine_license()
                self._send_json(lic_info)
            except Exception as exc:
                self._send_json({"ok": False, "activated": False, "code": "BRIDGE_ERROR", "error": str(exc)}, status=500)
            return

        super().do_GET()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route == "/api/apply_ota_update":
            td_mod.LAST_PING_TIME = time.time()
            try:
                st_code, upd_json, _, _ = _raw_cloud_request("GET", "update_info", timeout_sec=35.0)
                if st_code != 200 or not isinstance(upd_json, dict):
                    raise RuntimeError("Không lấy được thông tin bản cập nhật từ máy chủ Cloud.")
                app_upd = upd_json.get("appUpdate") or {}
                zip_url = str(app_upd.get("updateZipUrl") or "").strip()
                expected_sha = str(app_upd.get("updateSha256") or "").strip()
                latest_ver = str(app_upd.get("latestVersion") or "").strip()
                if not zip_url:
                    raise ValueError("Quản trị viên chưa cấu hình đường dẫn gói cập nhật (.zip).")
                res_ota = download_and_apply_ota_zip(
                    app_root=TRIAL_ROOT,
                    download_url=zip_url,
                    expected_sha256=expected_sha,
                    target_version=latest_ver,
                    restart_after=True,
                )
                self._send_json(res_ota)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return

        if route == "/api/license_activate":
            td_mod.LAST_PING_TIME = time.time()
            body = self._read_json_body()
            raw_key = str(body.get("key") or "").strip()
            try:
                code, res_dict = activate_current_machine_with_key(raw_key)
                self._send_json(res_dict, status=code)
            except Exception as exc:
                self._send_json({"ok": False, "activated": False, "code": "NETWORK_ERROR", "error": str(exc)}, status=502)
            return

        if route == "/api/license_reset_local":
            clear_local_license_vault()
            live_fp = compute_live_machine_fingerprint()
            self._send_json({
                "ok": True,
                "activated": False,
                "device_code": get_device_display_code(live_fp),
                "message": "Đã xóa bộ nhớ đệm bản quyền trên máy (Key trên Firestore vẫn giữ nguyên trạng thái đã khóa).",
            })
            return

        # Chặn cứng tất cả các lệnh dựng, xuất MP4 và đăng ký mã biên tập nếu máy chưa kích hoạt hoặc sai Fingerprint!
        if route in ("/api/run_edit", "/api/run_edit_queue", "/api/run_render_queue", "/api/register_hg_code"):
            lic_check = check_current_machine_license()
            if not lic_check.get("activated"):
                self._send_json({
                    "ok": False,
                    "code": lic_check.get("code", "LICENSE_REQUIRED"),
                    "error": lic_check.get("error") or lic_check.get("message") or "Thiết bị chưa kích hoạt bản quyền!",
                }, status=403)
                return

        super().do_POST()


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_bridge_server(
    port: int = DEFAULT_BRIDGE_PORT,
    cloud_api_url: str = DEFAULT_CLOUD_API_URL,
) -> ThreadingHTTPServer:
    global ACTIVE_CLOUD_API_URL
    ACTIVE_CLOUD_API_URL = cloud_api_url
    try:
        import app_logger as _al
        _al.init_app_logging(TRIAL_ROOT, app_tag="ThoDungCapCutCloud", version=str(globals().get("APP_VERSION", "0.2.7")))
    except Exception:
        pass
    srv = _ReusableThreadingHTTPServer(("127.0.0.1", port), FirebaseBridgeRequestHandler)
    return srv


def main() -> None:
    try:
        import app_logger as _al
        _al.init_app_logging(TRIAL_ROOT, app_tag="ThoDungCapCutCloud", version=str(globals().get("APP_VERSION", "0.2.7")))
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Thợ Dựng — CapCut Local Bridge (Hardware-Bound License)")
    ap.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT, help="Cổng Local Bridge (mặc định 18936)")
    ap.add_argument("--cloud-url", type=str, default=DEFAULT_CLOUD_API_URL, help="URL của Firebase Cloud Brain API")
    args = ap.parse_args()

    srv = start_bridge_server(port=args.port, cloud_api_url=args.cloud_url)
    print(f"[LOCAL BRIDGE] Đang lắng nghe tại http://127.0.0.1:{args.port} -> Cloud Brain: {args.cloud_url}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
