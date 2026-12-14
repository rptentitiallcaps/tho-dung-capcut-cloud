# -*- coding: utf-8 -*-
"""
main.py — Thợ Dựng Cloud Backend (Google Sheet Cloud + Local Desktop Engine — Không dùng Firebase)
==================================================================================================
Hệ thống Quản lý & Phân phối License Nội bộ Doanh nghiệp + Khóa Phần cứng + Đồng bộ Google Sheets:
  1. Cấp phát tự động theo Email công ty (`POST /api/cloud/license/claim_by_email`):
     - Kiểm duyệt kép: Tên miền công ty (`allowedDomains`) HOẶC Danh sách nhân sự (`allowedEmails`).
     - Giao dịch nguyên tử: Đảm bảo tuyệt đối **1 Email = Đúng 1 Key duy nhất**.
     - Tự động ghi / cập nhật dòng tương ứng lên Google Sheets công ty qua Webhook.
  2. Kích hoạt & Mở lại gắn liền phần cứng (`POST /api/cloud/license/activate` & `/verify`):
     - Chặn key sai (`404 KEY_NOT_FOUND`), chặn tranh chấp 2 máy (`403 KEY_ALREADY_USED`),
       chặn sao chép sang máy khác (`403 FINGERPRINT_MISMATCH`), và chặn tức thì key bị thu hồi (`403 KEY_REVOKED`).
  3. Trung tâm Kiểm soát Admin Realtime (`/api/cloud/admin/*`):
     - Theo dõi realtime toàn bộ nhân sự / key / mã máy / lần mở gần nhất.
     - Hỗ trợ 1 chạm: **Gỡ khóa máy cũ** (`reset_machine`), **Thu hồi / Khôi phục Key** (`revoke_key`),
       quản lý tên miền + danh sách Email nhân sự và đồng bộ 2 chiều Google Sheets + Auto-Update OTA.
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core_ip import (
    DEFAULT_CLAIM_VAULT_SECRET,
    PUBLIC_PRESET_CATALOG,
    compute_hw_binding_seal,
    decrypt_claim_key,
    hash_license_key,
    is_valid_sha256_hex,
    mask_license_key,
    solve_cloud_autograde_batch,
    solve_cloud_cut_plan,
    verify_hw_binding_seal,
)

DEFAULT_FREE_QUOTA = 10
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

DEFAULT_APP_UPDATE_INFO: Dict[str, Any] = {
    "latestVersion": "0.1.7",
    "updateZipUrl": "",
    "updateSha256": "",
    "forceUpdate": False,
    "releaseNotes": "",
}


def _sanitize_app_update(raw: Any, fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = dict(DEFAULT_APP_UPDATE_INFO)
    if isinstance(fallback, dict):
        base.update(fallback)
    if isinstance(raw, dict):
        if "latestVersion" in raw:
            base["latestVersion"] = str(raw.get("latestVersion") or "0.1.0").strip()[:32]
        if "updateZipUrl" in raw:
            base["updateZipUrl"] = str(raw.get("updateZipUrl") or "").strip()[:1024]
        if "updateSha256" in raw:
            base["updateSha256"] = str(raw.get("updateSha256") or "").strip().lower()[:128]
        if "forceUpdate" in raw:
            base["forceUpdate"] = bool(raw.get("forceUpdate", False))
        if "releaseNotes" in raw:
            base["releaseNotes"] = str(raw.get("releaseNotes") or "").strip()[:2000]
    return base

# Hook phục vụ kiểm thử tự động đồng bộ Google Sheets trong RAM (không cần mở mạng trong test)
CUSTOM_SHEET_WEBHOOK_TRANSPORT: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None


class QuotaExceededError(PermissionError):
    """Ngoại lệ khi tài khoản đã dùng hết hạn mức dựng."""


class UnauthorizedError(PermissionError):
    """Ngoại lệ khi thiếu xác thực hợp lệ."""


class LicenseLookupError(LookupError):
    """Ngoại lệ khi License Key sai hoặc không tồn tại trong kho 1.000 keys (404)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class LicenseSecurityError(PermissionError):
    """Ngoại lệ bảo mật bản quyền: sai máy, đã dùng, đã thu hồi hoặc email không thuộc công ty (403)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _normalize_email(raw_email: str) -> str:
    em = (raw_email or "").strip().lower()
    if not em or len(em) > 254 or not _EMAIL_RE.match(em):
        raise ValueError("Địa chỉ Email không hợp lệ.")
    return em


def _format_device_code_from_fp(fp: str) -> str:
    clean = (fp or "").strip().upper()
    if len(clean) >= 8:
        return f"HW-{clean[:4]}-{clean[4:8]}"
    return "HW-NONE"


def _status_label_vi(status: str) -> str:
    st = (status or "").strip().lower()
    if st == "used":
        return "Đang hoạt động"
    if st == "claimed":
        return "Đã nhận Key (Chờ nhập)"
    if st == "revoked":
        return "Đã thu hồi"
    return "Chưa cấp"


def _now_vn_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _is_email_authorized_for_org(email: str, org_cfg: Dict[str, Any]) -> Tuple[bool, str]:
    em = _normalize_email(email)
    domain = em.split("@", 1)[1]

    admin_emails = {str(x).strip().lower() for x in (org_cfg.get("adminEmails") or []) if str(x).strip()}
    allowed_emails = {str(x).strip().lower() for x in (org_cfg.get("allowedEmails") or []) if str(x).strip()}
    allowed_domains = {
        str(x).strip().lower().lstrip("@")
        for x in (org_cfg.get("allowedDomains") or [])
        if str(x).strip()
    }

    if em in admin_emails:
        return True, "admin"
    if em in allowed_emails:
        return True, "whitelist"
    if domain in allowed_domains:
        return True, "domain"
    if not admin_emails and not allowed_emails and not allowed_domains:
        return False, "ORG_POLICY_EMPTY"
    return False, "EMAIL_NOT_AUTHORIZED"


class _GoogleAppsScriptRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Google Apps Script trả về HTTP 302 từ POST sang URL echo GET trên `script.googleusercontent.com`."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (301, 302, 303, 307, 308):
            return urllib.request.Request(newurl, data=None, headers={"Accept": "application/json"}, method="GET")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _make_https_ssl_context():
    import ssl

    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    return ctx


def _connect_tcp_ipv4_preferred(host: str, port: int, read_timeout: float, source_address=None):
    """
    Ưu tiên kết nối qua IPv4 (`AF_INET`) trước IPv6 (`AF_INET6`) với connect-timeout ngắn (6s),
    khắc phục triệt để lỗi treo 18-21s (`timed out`) trên các nhà mạng Việt Nam (VNPT/Viettel/FPT)
    khi router cấp IPv6 chập chờn làm Python `urllib` tuần tự chờ hết timeout ở IPv6.
    """
    import socket

    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    infos.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)

    connect_timeout = min(6.0, max(2.5, float(read_timeout or 15.0) * 0.45))
    last_err: Optional[BaseException] = None
    for af, socktype, proto, _canon, sa in infos:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(connect_timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            sock.settimeout(read_timeout)
            return sock
        except OSError as err:
            last_err = err
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError(f"Không phân giải được địa chỉ máy chủ: {host}:{port}")


class _FastIPv4HTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        raw_sock = _connect_tcp_ipv4_preferred(
            self.host,
            self.port,
            read_timeout=float(self.timeout or 22.0),
            source_address=self.source_address,
        )
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _FastIPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_FastIPv4HTTPSConnection, req, context=self._context)


def _clean_sheet_timestamp(raw_val: Any) -> str:
    s = str(raw_val or "").strip()
    if not s:
        return ""
    if "GMT" in s and len(s) >= 24:
        try:
            from email.utils import parsedate_to_datetime

            # VD: "Wed Nov 18 2026 07:41:45 GMT+0700 (Giờ Đông Dương)" -> cắt phần ngoặc
            base_s = s.split("(")[0].strip()
            dt = datetime.strptime(base_s[:24], "%a %b %d %Y %H:%M:%S")
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return s.split("(")[0].strip()
    return s


def _invoke_google_sheet_webhook(
    webhook_url: str,
    payload: Dict[str, Any],
    timeout_sec: float = 22.0,
    max_retries: int = 3,
) -> Dict[str, Any]:
    import http.client
    import socket

    url = (webhook_url or "").strip()
    if not url:
        return {"ok": False, "skipped": True}
    if CUSTOM_SHEET_WEBHOOK_TRANSPORT is not None:
        return CUSTOM_SHEET_WEBHOOK_TRANSPORT(url, payload)

    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ssl_ctx = _make_https_ssl_context()
    attempts = max(1, int(max_retries))
    last_exc: Optional[BaseException] = None

    for attempt_idx in range(attempts):
        opener = urllib.request.build_opener(
            _FastIPv4HTTPSHandler(context=ssl_ctx),
            _GoogleAppsScriptRedirectHandler(),
        )
        req = urllib.request.Request(
            url,
            data=raw,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "Connection": "close",
            },
            method="POST",
        )
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                txt = resp.read().decode("utf-8", errors="replace")
                try:
                    return json.loads(txt) if txt else {"ok": True}
                except Exception:
                    return {
                        "ok": False,
                        "error": "Phản hồi từ Google Sheet không phải JSON (kiểm tra quyền 'Bất kỳ ai' khi Deploy Apps Script).",
                        "raw": txt[:300],
                    }
        except urllib.error.HTTPError as he:
            last_exc = he
            if he.code in (429, 500, 502, 503, 504) and attempt_idx + 1 < attempts:
                time.sleep(0.8 * (attempt_idx + 1))
                continue
            err_body = ""
            try:
                err_body = he.read().decode("utf-8", errors="replace")[:240]
            except Exception:
                pass
            raise RuntimeError(f"Máy chủ Cloud trả mã HTTP {he.code}. {err_body}".strip()) from he
        except (TimeoutError, socket.timeout, urllib.error.URLError, http.client.HTTPException, ConnectionError, OSError) as net_err:
            last_exc = net_err
            if attempt_idx + 1 < attempts:
                time.sleep(0.75 * (attempt_idx + 1))
                continue

    if isinstance(last_exc, (TimeoutError, socket.timeout)) or "timed out" in str(last_exc).lower():
        raise TimeoutError(
            "Máy chủ xác thực Cloud đang phản hồi chậm do đường truyền mạng. Vui lòng thử lại sau vài giây."
        ) from last_exc
    raise RuntimeError(
        f"Không thể kết nối tới máy chủ xác thực Cloud (vui lòng kiểm tra kết nối Internet): {last_exc}"
    ) from last_exc


def _sync_row_to_google_sheet_bg(org_cfg: Dict[str, Any], row_payload: Dict[str, Any]) -> None:
    webhook_url = str(org_cfg.get("googleSheetWebhookUrl") or "").strip()
    if not webhook_url:
        return
    full_payload = {
        "action": "UPSERT_LICENSE_ROW",
        "secret": str(org_cfg.get("sheetSecret") or ""),
        **row_payload,
    }
    if CUSTOM_SHEET_WEBHOOK_TRANSPORT is not None:
        try:
            _invoke_google_sheet_webhook(webhook_url, full_payload)
        except Exception:
            pass
        return

    def _runner() -> None:
        try:
            _invoke_google_sheet_webhook(webhook_url, full_payload, timeout_sec=8.0)
        except Exception:
            pass

    threading.Thread(target=_runner, daemon=True).start()


def _resolve_and_validate_key_and_fp(
    key_hash_or_raw: str,
    fingerprint: str,
    raw_key_fallback: str = "",
) -> Tuple[str, str]:
    kh = (key_hash_or_raw or "").strip().lower()
    if not is_valid_sha256_hex(kh):
        cand_raw = raw_key_fallback or key_hash_or_raw
        hashed = hash_license_key(cand_raw) if cand_raw else None
        if not hashed:
            raise LicenseLookupError("KEY_NOT_FOUND", "Key không đúng hoặc không tồn tại.")
        kh = hashed

    fp = (fingerprint or "").strip().lower()
    if not is_valid_sha256_hex(fp):
        raise LicenseSecurityError("INVALID_FINGERPRINT", "Thiếu định danh phần cứng thiết bị.")
    return kh, fp


# ═════════════════════════════════════════════════════════════════════════════
# 1. TRỪU TƯỢNG HOÁ STORAGE & AUTH (Hỗ trợ cả Firebase thật & Local Simulator)
# ═════════════════════════════════════════════════════════════════════════════

class CloudBackendAdapter:
    mode: str = "firebase_admin"

    def activate_hardware_license(self, key_hash: str, fingerprint: str) -> Dict[str, Any]:
        raise NotImplementedError

    def verify_hardware_license(self, key_hash: str, fingerprint: str) -> Dict[str, Any]:
        raise NotImplementedError

    def claim_license_by_company_email(self, email: str, display_name: str = "") -> Dict[str, Any]:
        raise NotImplementedError

    def get_org_policy(self) -> Dict[str, Any]:
        raise NotImplementedError

    def update_org_policy(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def get_admin_dashboard_snapshot(self) -> Dict[str, Any]:
        raise NotImplementedError

    def admin_reset_machine(self, key_hash: str) -> Dict[str, Any]:
        raise NotImplementedError

    def admin_set_revoked(self, key_hash: str, revoke: bool) -> Dict[str, Any]:
        raise NotImplementedError

    def get_license_pool_stats(self) -> Dict[str, int]:
        return {"total": 1000, "unused": 0, "claimed": 0, "used": 0, "revoked": 0}

    def get_app_update_info(self, allow_network: bool = False, force_refresh: bool = False) -> Dict[str, Any]:
        org = self.get_org_policy()
        return _sanitize_app_update(org.get("appUpdate"))

    def verify_token(self, auth_header: str) -> Dict[str, Any]:
        raise NotImplementedError

    def get_or_init_license(self, user_claims: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def consume_edit_quota_and_log_job(self, user_claims: Dict[str, Any], job_meta: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def list_user_presets(self, uid: str) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def save_user_preset(self, uid: str, preset_data: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError


class GoogleSheetCloudBackend(CloudBackendAdapter):
    """
    Backend Đám Mây qua Google Sheet Apps Script HTTPS (`google_sheet_webhook.gs`):
    Cho phép tất cả máy tính nhân sự ở mọi mạng Wi-Fi / Internet đồng bộ Realtime 100%
    về cùng 1 trang Admin & Google Sheet mà không cần cài Node.js hay thẻ thanh toán Cloud.
    """

    mode = "google_sheet_cloud"

    def __init__(
        self,
        sheet_cloud_url: str,
        admin_passcode: str = "admin123",
        presets_file: Optional[Path] = None,
    ) -> None:
        self._sheet_url = sheet_cloud_url.strip()
        self._admin_passcode = (admin_passcode or "admin123").strip()
        self._presets_file = presets_file or (Path(__file__).resolve().parent.parent / ".user_presets_vault.json")
        self._verify_cache: Dict[Tuple[str, str], float] = {}
        self._app_update_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._dashboard_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._cache_lock = threading.Lock()
        self._update_fetch_lock = threading.Lock()
        self._dashboard_fetch_lock = threading.Lock()
        self._presets_lock = threading.Lock()

    @property
    def sheet_url(self) -> str:
        return self._sheet_url

    def _call_sheet(self, payload: Dict[str, Any], timeout_sec: float = 22.0, max_retries: int = 3) -> Dict[str, Any]:
        res = _invoke_google_sheet_webhook(self._sheet_url, payload, timeout_sec=timeout_sec, max_retries=max_retries)
        if not res.get("ok"):
            http_st = int(res.get("httpStatus") or 500)
            code = str(res.get("code") or "SHEET_CLOUD_ERROR")
            msg = str(res.get("error") or "Lỗi kết nối Google Sheet Cloud.")
            if http_st == 404:
                raise LicenseLookupError(code, msg)
            if http_st == 401:
                raise UnauthorizedError(msg)
            if http_st == 403:
                raise LicenseSecurityError(code, msg)
            raise RuntimeError(msg)
        return res

    def seed_pool_1000_to_sheet(
        self,
        local_state_file: Optional[Path] = None,
        org_policy_init: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        root_dir = Path(__file__).resolve().parent.parent
        admin_dir = root_dir / "admin_private_keys"
        hashed_p = admin_dir / "firestore_licenses_1000_hashed.json"
        vault_p = admin_dir / "firestore_claim_vault_1000_encrypted.json"

        hashed_docs = json.loads(hashed_p.read_text(encoding="utf-8")) if hashed_p.is_file() else {}
        vault_docs = json.loads(vault_p.read_text(encoding="utf-8")) if vault_p.is_file() else {}
        local_lics: Dict[str, Any] = {}
        if local_state_file and local_state_file.is_file():
            try:
                ldb = json.loads(local_state_file.read_text(encoding="utf-8"))
                local_lics = ldb.get("licenses") or {}
                if not vault_docs:
                    vault_docs = ldb.get("claim_vault") or {}
                if not hashed_docs:
                    hashed_docs = local_lics
            except Exception:
                pass

        items: List[Dict[str, Any]] = []
        for idx, (kh, vdoc) in enumerate(vault_docs.items(), start=1):
            ldoc = local_lics.get(kh) or hashed_docs.get(kh) or {}
            items.append({
                "slotIndex": int(vdoc.get("slotIndex") or idx),
                "keyHash": kh,
                "cipherKey": str(vdoc["cipherKey"]),
                "maskedKey": str(vdoc.get("maskedKey") or ""),
                "status": str(ldoc.get("status") or "unused"),
                "fingerprint": str(ldoc.get("fingerprint") or ""),
                "deviceCode": str(ldoc.get("deviceCode") or ""),
                "assignedEmail": str(ldoc.get("assignedEmail") or ""),
                "assignedName": str(ldoc.get("assignedName") or ""),
                "claimedAt": str(ldoc.get("claimedAt") or ""),
                "lastActiveAt": str(ldoc.get("lastActiveStr") or ""),
                "resetCount": int(ldoc.get("resetCount") or 0),
            })

        total_added = 0
        chunk_sz = 500
        for start in range(0, max(1, len(items)), chunk_sz):
            chunk = items[start : start + chunk_sz]
            pl: Dict[str, Any] = {
                "action": "SEED_POOL_1000",
                "adminSecret": self._admin_passcode,
                "items": chunk,
            }
            if start == 0 and org_policy_init:
                pl["orgPolicy"] = org_policy_init
            r = self._call_sheet(pl, timeout_sec=30.0)
            total_added += int(r.get("added") or 0)
        return {"added": total_added, "total": len(items)}

    def get_org_policy(self) -> Dict[str, Any]:
        return {
            "allowedDomains": [],
            "allowedEmails": [],
            "adminEmails": [],
            "adminPasscode": self._admin_passcode,
            "googleSheetWebhookUrl": self._sheet_url,
            "sheetSecret": "",
            "appUpdate": self.get_app_update_info(allow_network=False),
        }

    def get_app_update_info(self, allow_network: bool = False, force_refresh: bool = False) -> Dict[str, Any]:
        now_t = time.time()
        with self._cache_lock:
            if (
                not force_refresh
                and self._app_update_cache is not None
                and (not allow_network or self._app_update_cache[0] > now_t)
            ):
                return dict(self._app_update_cache[1])
        if not allow_network:
            return dict(DEFAULT_APP_UPDATE_INFO)
        with self._update_fetch_lock:
            now_t = time.time()
            with self._cache_lock:
                if not force_refresh and self._app_update_cache is not None and self._app_update_cache[0] > now_t:
                    return dict(self._app_update_cache[1])
            try:
                res = _invoke_google_sheet_webhook(
                    self._sheet_url,
                    {"action": "GET_APP_UPDATE_INFO"},
                    timeout_sec=14.0,
                    max_retries=2,
                )
                if res.get("ok") and isinstance(res.get("appUpdate"), dict):
                    clean = _sanitize_app_update(res["appUpdate"])
                    with self._cache_lock:
                        self._app_update_cache = (time.time() + 45.0, clean)
                    return dict(clean)
            except Exception:
                pass
        return dict(DEFAULT_APP_UPDATE_INFO)

    def _probe_live_ota_endpoint(self, expected_zip_url: str = "") -> Tuple[str, str]:
        """
        Kiểm thử trực tiếp lệnh `GET_APP_UPDATE_INFO` trên URL Google Apps Script giống hệt máy người dùng:
          - Phát hiện ngay nếu bản Apps Script đang triển khai trên Google Sheet là bản cũ (thiếu `GET_APP_UPDATE_INFO`
            hoặc chưa lưu `appUpdate`), giúp Admin biết ngay lý do máy cũ chưa nhận được thông báo cập nhật!
        """
        if CUSTOM_SHEET_WEBHOOK_TRANSPORT is not None:
            return "LIVE_OK", ""
        try:
            probe = _invoke_google_sheet_webhook(
                self._sheet_url,
                {"action": "GET_APP_UPDATE_INFO"},
                timeout_sec=12.0,
                max_retries=1,
            )
            if not probe.get("ok") or not isinstance(probe.get("appUpdate"), dict):
                return "OUTDATED_APPS_SCRIPT", str(probe.get("error") or "Unknown action: GET_APP_UPDATE_INFO")
            live_upd = _sanitize_app_update(probe.get("appUpdate"))
            if expected_zip_url and str(live_upd.get("updateZipUrl") or "").strip() != expected_zip_url.strip():
                return "APPS_SCRIPT_NOT_SAVED", "Apps Script trên Google Sheet chưa lưu trường appUpdate."
            return "LIVE_OK", ""
        except Exception as exc:
            return "PROBE_NETWORK_WARN", str(exc)

    def update_org_policy(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        new_pass = str(updates.get("adminPasscode") or "").strip()
        pl: Dict[str, Any] = {
            "action": "CLOUD_ADMIN_UPDATE_POLICY",
            "adminSecret": self._admin_passcode,
        }
        if "allowedDomains" in updates and isinstance(updates["allowedDomains"], list):
            pl["allowedDomains"] = sorted({str(x).strip().lower().lstrip("@") for x in updates["allowedDomains"] if str(x).strip()})
        if "allowedEmails" in updates and isinstance(updates["allowedEmails"], list):
            pl["allowedEmails"] = sorted({str(x).strip().lower() for x in updates["allowedEmails"] if "@" in str(x)})
        if "adminEmails" in updates and isinstance(updates["adminEmails"], list):
            pl["adminEmails"] = sorted({str(x).strip().lower() for x in updates["adminEmails"] if "@" in str(x)})
        if "appUpdate" in updates and isinstance(updates["appUpdate"], dict):
            pl["appUpdate"] = _sanitize_app_update(updates["appUpdate"])
        if new_pass:
            pl["newAdminSecret"] = new_pass

        r = self._call_sheet(pl)
        if new_pass:
            self._admin_passcode = new_pass
        cfg = r.get("orgConfig") or {}
        cfg["googleSheetWebhookUrl"] = self._sheet_url
        saved_upd = _sanitize_app_update(cfg.get("appUpdate") or pl.get("appUpdate"))
        cfg["appUpdate"] = saved_upd

        req_zip = str((pl.get("appUpdate") or {}).get("updateZipUrl") or "").strip()
        ota_st, ota_err = self._probe_live_ota_endpoint(expected_zip_url=req_zip)
        cfg["otaVerifyStatus"] = ota_st
        cfg["otaVerifyError"] = ota_err

        with self._cache_lock:
            self._app_update_cache = (time.time() + 45.0, dict(cfg["appUpdate"]))
            self._dashboard_cache = None
        return cfg

    def claim_license_by_company_email(self, email: str, display_name: str = "") -> Dict[str, Any]:
        em = _normalize_email(email)
        r = self._call_sheet({
            "action": "CLOUD_CLAIM_BY_EMAIL",
            "email": em,
            "displayName": (display_name or em.split("@")[0]).strip()[:100],
        })
        plain_k = decrypt_claim_key(str(r["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
        masked_k = str(r.get("maskedKey") or mask_license_key(plain_k))
        if not r.get("alreadyClaimed"):
            # Cập nhật mã Key đầy đủ lên tab `QuanLyKey` để Admin dễ tra cứu
            threading.Thread(
                target=lambda: _invoke_google_sheet_webhook(self._sheet_url, {
                    "action": "UPSERT_LICENSE_ROW",
                    "email": em,
                    "displayName": r.get("displayName", ""),
                    "licenseKey": plain_k,
                    "maskedKey": masked_k,
                    "status": "claimed",
                    "deviceCode": "",
                    "claimedAt": r.get("claimedAt", ""),
                    "lastActiveAt": r.get("claimedAt", ""),
                    "resetCount": 0,
                    "note": "Nhận Key qua Email công ty",
                }),
                daemon=True,
            ).start()
        return {
            "alreadyClaimed": bool(r.get("alreadyClaimed")),
            "email": em,
            "displayName": str(r.get("displayName") or ""),
            "licenseKey": plain_k,
            "maskedKey": masked_k,
            "keyHash": str(r.get("keyHash") or ""),
            "status": str(r.get("status") or "claimed"),
            "deviceCode": str(r.get("deviceCode") or ""),
            "claimedAt": str(r.get("claimedAt") or ""),
        }

    def activate_hardware_license(self, key_hash: str, fingerprint: str) -> Dict[str, Any]:
        dev_code = _format_device_code_from_fp(fingerprint)
        r = self._call_sheet({
            "action": "CLOUD_ACTIVATE_KEY",
            "key_hash": key_hash,
            "fingerprint": fingerprint,
            "device_code": dev_code,
        })
        with self._cache_lock:
            self._verify_cache[(key_hash, fingerprint)] = time.time() + 300.0
            self._dashboard_cache = None
        return {
            "activated": True,
            "firstTime": bool(r.get("firstTime", True)),
            "status": "used",
            "keyHashPrefix": key_hash[:12],
            "deviceCode": str(r.get("deviceCode") or dev_code),
        }

    def verify_hardware_license(self, key_hash: str, fingerprint: str) -> Dict[str, Any]:
        now_t = time.time()
        with self._cache_lock:
            exp = self._verify_cache.get((key_hash, fingerprint), 0.0)
            if exp > now_t:
                return {"verified": True, "status": "used", "keyHashPrefix": key_hash[:12]}
        self._call_sheet({
            "action": "CLOUD_VERIFY_KEY",
            "key_hash": key_hash,
            "fingerprint": fingerprint,
        })
        with self._cache_lock:
            self._verify_cache[(key_hash, fingerprint)] = time.time() + 300.0
        return {"verified": True, "status": "used", "keyHashPrefix": key_hash[:12]}

    def get_admin_dashboard_snapshot(self) -> Dict[str, Any]:
        now_t = time.time()
        with self._cache_lock:
            if self._dashboard_cache is not None and self._dashboard_cache[0] > now_t:
                return dict(self._dashboard_cache[1])
        with self._dashboard_fetch_lock:
            now_t = time.time()
            with self._cache_lock:
                if self._dashboard_cache is not None and self._dashboard_cache[0] > now_t:
                    return dict(self._dashboard_cache[1])
            r = self._call_sheet({
                "action": "CLOUD_ADMIN_DASHBOARD",
                "adminSecret": self._admin_passcode,
            })
            recs: List[Dict[str, Any]] = []
            for item in r.get("records") or []:
                plain_k = ""
                if item.get("cipherKey"):
                    try:
                        plain_k = decrypt_claim_key(str(item["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
                    except Exception:
                        plain_k = ""
                recs.append({
                    "keyHash": str(item.get("keyHash") or ""),
                    "licenseKey": plain_k,
                    "maskedKey": str(item.get("maskedKey") or ""),
                    "email": str(item.get("email") or ""),
                    "displayName": str(item.get("displayName") or ""),
                    "status": str(item.get("status") or "claimed"),
                    "statusLabel": _status_label_vi(str(item.get("status") or "claimed")),
                    "deviceCode": str(item.get("deviceCode") or ""),
                    "claimedAt": _clean_sheet_timestamp(item.get("claimedAt")),
                    "lastActiveAt": _clean_sheet_timestamp(item.get("lastActiveAt")),
                    "resetCount": int(item.get("resetCount") or 0),
                })
            recs.sort(key=lambda x: (x["lastActiveAt"] or x["claimedAt"] or ""), reverse=True)
            org = r.get("orgConfig") or {}
            app_upd = _sanitize_app_update(org.get("appUpdate"))
            ota_status = getattr(self, "_cached_ota_probe_status", "")
            if not ota_status:
                ota_status, _ = self._probe_live_ota_endpoint(expected_zip_url=str(app_upd.get("updateZipUrl") or ""))
                self._cached_ota_probe_status = ota_status if ota_status == "LIVE_OK" else ""
            snap_out = {
                "stats": r.get("stats") or {"total": 1000, "unused": 1000, "claimed": 0, "used": 0, "revoked": 0},
                "records": recs,
                "orgConfig": {
                    "allowedDomains": list(org.get("allowedDomains") or []),
                    "allowedEmails": list(org.get("allowedEmails") or []),
                    "adminEmails": list(org.get("adminEmails") or []),
                    "googleSheetWebhookUrl": self._sheet_url,
                    "hasSheetSecret": False,
                    "sheetCloudConnected": True,
                    "appUpdate": app_upd,
                    "otaVerifyStatus": ota_status,
                },
            }
            with self._cache_lock:
                self._app_update_cache = (time.time() + 45.0, dict(app_upd))
                self._dashboard_cache = (time.time() + 4.0, snap_out)
            return dict(snap_out)

    def admin_reset_machine(self, key_hash: str) -> Dict[str, Any]:
        with self._cache_lock:
            self._verify_cache.clear()
            self._dashboard_cache = None
        r = self._call_sheet({
            "action": "CLOUD_ADMIN_RESET_MACHINE",
            "adminSecret": self._admin_passcode,
            "key_hash": key_hash,
        })
        return {"keyHash": key_hash, "status": r.get("status", "claimed"), "resetCount": int(r.get("resetCount") or 1)}

    def admin_set_revoked(self, key_hash: str, revoke: bool) -> Dict[str, Any]:
        with self._cache_lock:
            self._verify_cache.clear()
            self._dashboard_cache = None
        r = self._call_sheet({
            "action": "CLOUD_ADMIN_REVOKE_KEY",
            "adminSecret": self._admin_passcode,
            "key_hash": key_hash,
            "revoke": bool(revoke),
        })
        return {"keyHash": key_hash, "status": r.get("status", "revoked" if revoke else "used")}

    def verify_token(self, auth_header: str) -> Dict[str, Any]:
        raise UnauthorizedError("Sử dụng xác thực phần cứng trên Google Sheet Cloud.")

    def get_or_init_license(self, user_claims: Dict[str, Any]) -> Dict[str, Any]:
        return {"uid": user_claims["uid"], "tier": "studio", "quotaUsed": 0, "quotaLimit": -1}

    def consume_edit_quota_and_log_job(self, user_claims: Dict[str, Any], job_meta: Dict[str, Any]) -> Dict[str, Any]:
        return {"uid": user_claims["uid"], "tier": "studio", "quotaUsed": 0, "quotaLimit": -1, "jobId": uuid.uuid4().hex[:8]}

    def list_user_presets(self, uid: str) -> List[Dict[str, Any]]:
        with self._presets_lock:
            if not self._presets_file.is_file():
                return []
            try:
                raw = json.loads(self._presets_file.read_text(encoding="utf-8", errors="replace"))
                user_list = (raw.get(uid) or []) if isinstance(raw, dict) else []
                return [p for p in user_list if isinstance(p, dict)][:50]
            except Exception:
                return []

    def save_user_preset(self, uid: str, preset_data: Dict[str, Any]) -> Dict[str, Any]:
        pid = str(preset_data.get("id") or uuid.uuid4().hex[:12])[:64]
        name = str(preset_data.get("name") or "Preset mới").strip()[:80]
        if not name:
            raise ValueError("Tên Preset không được để trống.")
        item = {
            "id": pid,
            "name": name,
            "style": str(preset_data.get("style") or "chill_relax")[:40],
            "colorPreset": str(preset_data.get("colorPreset") or "default_clean")[:40],
            "crossDissolve": str(preset_data.get("crossDissolve") or "auto")[:40],
            "autoZoom": bool(preset_data.get("autoZoom", True)),
        }
        with self._presets_lock:
            db: Dict[str, Any] = {}
            if self._presets_file.is_file():
                try:
                    loaded = json.loads(self._presets_file.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(loaded, dict):
                        db = loaded
                except Exception:
                    db = {}
            cur_list = [p for p in (db.get(uid) or []) if isinstance(p, dict) and str(p.get("id") or "") != pid]
            cur_list.insert(0, item)
            db[uid] = cur_list[:50]
            self._presets_file.parent.mkdir(parents=True, exist_ok=True)
            self._presets_file.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")
        return item


class LocalJsonFirestoreBackend(CloudBackendAdapter):
    """
    Bộ mô phỏng Firestore cục bộ với Khóa Giao Dịch Nguyên Tử (`threading.Lock()`),
    hỗ trợ đầy đủ Cấp phát Key theo Email công ty, Đồng bộ Google Sheets & Admin Realtime.
    """

    mode = "local_firebase_simulator"

    def __init__(
        self,
        state_file: Path,
        seed_hashed_file: Optional[Path] = None,
        seed_claim_vault_file: Optional[Path] = None,
    ) -> None:
        self._state_file = state_file
        admin_dir = Path(__file__).resolve().parent.parent / "admin_private_keys"
        self._seed_hashed_file = seed_hashed_file or (admin_dir / "firestore_licenses_1000_hashed.json")
        self._seed_claim_vault_file = seed_claim_vault_file or (admin_dir / "firestore_claim_vault_1000_encrypted.json")
        self._lock = threading.Lock()
        self._ensure_init()

    def _ensure_init(self) -> None:
        with self._lock:
            now_iso = datetime.now(timezone.utc).isoformat()
            db: Dict[str, Any] = {}
            if self._state_file.is_file():
                try:
                    db = json.loads(self._state_file.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    db = {}

            changed = False
            if "users" not in db:
                db["users"] = {
                    "trial-pro-user": {
                        "email": "creator@thodung.studio",
                        "displayName": "Thợ Dựng Creator (Pro)",
                        "tier": "pro",
                        "quotaUsed": 0,
                        "quotaLimit": 500,
                        "createdAt": now_iso,
                        "updatedAt": now_iso,
                        "presets": [],
                        "jobs": [],
                    }
                }
                changed = True

            lic_map = db.setdefault("licenses", {})
            if not lic_map and self._seed_hashed_file and self._seed_hashed_file.is_file():
                try:
                    seeded = json.loads(self._seed_hashed_file.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(seeded, dict):
                        lic_map.update(seeded)
                        changed = True
                except Exception:
                    pass

            vault_map = db.setdefault("claim_vault", {})
            if not vault_map and self._seed_claim_vault_file and self._seed_claim_vault_file.is_file():
                try:
                    seeded_v = json.loads(self._seed_claim_vault_file.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(seeded_v, dict):
                        vault_map.update(seeded_v)
                        changed = True
                except Exception:
                    pass

            if "employee_claims" not in db:
                db["employee_claims"] = {}
                changed = True

            org_cfg = db.setdefault("org_config", {})
            for k_def, v_def in (
                ("allowedDomains", []),
                ("allowedEmails", []),
                ("adminEmails", []),
                ("adminPasscode", "admin123"),
                ("googleSheetWebhookUrl", ""),
                ("sheetSecret", ""),
                ("appUpdate", dict(DEFAULT_APP_UPDATE_INFO)),
            ):
                if k_def not in org_cfg:
                    org_cfg[k_def] = v_def
                    changed = True

            if changed or not self._state_file.is_file():
                self._state_file.parent.mkdir(parents=True, exist_ok=True)
                self._state_file.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")

    def _read_db(self) -> Dict[str, Any]:
        try:
            return json.loads(self._state_file.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return {"users": {}, "licenses": {}, "claim_vault": {}, "employee_claims": {}, "org_config": {}}

    def _write_db(self, db: Dict[str, Any]) -> None:
        self._state_file.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")

    def get_org_policy(self) -> Dict[str, Any]:
        with self._lock:
            db = self._read_db()
            org = db.get("org_config") or {}
            return {
                "allowedDomains": list(org.get("allowedDomains") or []),
                "allowedEmails": list(org.get("allowedEmails") or []),
                "adminEmails": list(org.get("adminEmails") or []),
                "adminPasscode": str(org.get("adminPasscode") or "admin123"),
                "googleSheetWebhookUrl": str(org.get("googleSheetWebhookUrl") or ""),
                "sheetSecret": str(org.get("sheetSecret") or ""),
                "appUpdate": _sanitize_app_update(org.get("appUpdate")),
            }

    def update_org_policy(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            db = self._read_db()
            org = db.setdefault("org_config", {})
            if "allowedDomains" in updates and isinstance(updates["allowedDomains"], list):
                org["allowedDomains"] = sorted({str(x).strip().lower().lstrip("@") for x in updates["allowedDomains"] if str(x).strip()})
            if "allowedEmails" in updates and isinstance(updates["allowedEmails"], list):
                org["allowedEmails"] = sorted({str(x).strip().lower() for x in updates["allowedEmails"] if "@" in str(x)})
            if "adminEmails" in updates and isinstance(updates["adminEmails"], list):
                org["adminEmails"] = sorted({str(x).strip().lower() for x in updates["adminEmails"] if "@" in str(x)})
            if "googleSheetWebhookUrl" in updates:
                org["googleSheetWebhookUrl"] = str(updates.get("googleSheetWebhookUrl") or "").strip()
            if "sheetSecret" in updates and updates["sheetSecret"] is not None:
                org["sheetSecret"] = str(updates["sheetSecret"]).strip()
            if "adminPasscode" in updates and str(updates.get("adminPasscode") or "").strip():
                org["adminPasscode"] = str(updates["adminPasscode"]).strip()
            if "appUpdate" in updates and isinstance(updates["appUpdate"], dict):
                org["appUpdate"] = _sanitize_app_update(updates["appUpdate"], fallback=org.get("appUpdate"))
            self._write_db(db)
            return dict(org)

    def get_license_pool_stats(self) -> Dict[str, int]:
        with self._lock:
            db = self._read_db()
            lics = db.get("licenses") or {}
            stats = {"total": len(lics), "unused": 0, "claimed": 0, "used": 0, "revoked": 0}
            for v in lics.values():
                if isinstance(v, dict):
                    st = str(v.get("status") or "unused").lower()
                    stats[st] = stats.get(st, 0) + 1
            return stats

    def claim_license_by_company_email(self, email: str, display_name: str = "") -> Dict[str, Any]:
        em = _normalize_email(email)
        sync_payload: Optional[Dict[str, Any]] = None
        org_snapshot: Dict[str, Any] = {}

        with self._lock:
            db = self._read_db()
            org_snapshot = dict(db.get("org_config") or {})
            ok_auth, reason = _is_email_authorized_for_org(em, org_snapshot)
            if not ok_auth:
                if reason == "ORG_POLICY_EMPTY":
                    raise LicenseSecurityError("ORG_POLICY_EMPTY", "Quản trị viên chưa cấu hình tên miền hoặc danh sách Email công ty.")
                raise LicenseSecurityError("EMAIL_NOT_AUTHORIZED", "Email này không thuộc quản lý của công ty.")

            emp_claims = db.setdefault("employee_claims", {})
            lics = db.setdefault("licenses", {})
            vault = db.setdefault("claim_vault", {})
            now_str = _now_vn_str()

            if em in emp_claims:
                existing = emp_claims[em]
                kh = str(existing.get("keyHash") or "")
                l_doc = lics.get(kh) or {}
                st = str(l_doc.get("status") or "claimed").lower()
                if st == "revoked":
                    raise LicenseSecurityError("KEY_REVOKED", "Key của tài khoản này đã bị Quản trị viên thu hồi.")
                v_doc = vault.get(kh) or {}
                if not v_doc.get("cipherKey"):
                    raise LicenseSecurityError("VAULT_UNAVAILABLE", "Máy chủ này không giữ kho cấp phát Key (chỉ Server trung tâm được cấp Key).")
                plain_k = decrypt_claim_key(str(v_doc["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
                return {
                    "alreadyClaimed": True,
                    "email": em,
                    "displayName": str(existing.get("displayName") or display_name),
                    "licenseKey": plain_k,
                    "maskedKey": str(existing.get("maskedKey") or mask_license_key(plain_k)),
                    "keyHash": kh,
                    "status": st,
                    "deviceCode": str(l_doc.get("deviceCode") or ""),
                    "claimedAt": str(existing.get("claimedAt") or now_str),
                }

            if not vault:
                raise LicenseSecurityError("VAULT_UNAVAILABLE", "Kho cấp phát Key chỉ hoạt động trên Máy chủ Trung tâm / Firebase Cloud.")

            candidates = [
                kh for kh, v_doc in vault.items()
                if isinstance(v_doc, dict)
                and not v_doc.get("claimed")
                and str((lics.get(kh) or {}).get("status") or "unused") == "unused"
            ]
            if not candidates:
                raise LicenseSecurityError("POOL_EXHAUSTED", "Kho 1.000 License Key của công ty đã được cấp phát hết.")

            chosen_kh = random.choice(candidates)
            v_doc = vault[chosen_kh]
            plain_k = decrypt_claim_key(str(v_doc["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
            masked_k = str(v_doc.get("maskedKey") or mask_license_key(plain_k))
            clean_name = (display_name or em.split("@")[0]).strip()[:100]

            v_doc["claimed"] = True
            v_doc["claimedByEmail"] = em
            v_doc["claimedAt"] = now_str

            emp_claims[em] = {
                "email": em,
                "displayName": clean_name,
                "keyHash": chosen_kh,
                "maskedKey": masked_k,
                "claimedAt": now_str,
            }

            l_doc = lics.setdefault(chosen_kh, {})
            l_doc["status"] = "claimed"
            l_doc["assignedEmail"] = em
            l_doc["assignedName"] = clean_name
            l_doc["claimedAt"] = now_str
            l_doc.setdefault("fingerprint", "")
            l_doc.setdefault("deviceCode", "")
            l_doc.setdefault("resetCount", 0)

            self._write_db(db)
            res = {
                "alreadyClaimed": False,
                "email": em,
                "displayName": clean_name,
                "licenseKey": plain_k,
                "maskedKey": masked_k,
                "keyHash": chosen_kh,
                "status": "claimed",
                "deviceCode": "",
                "claimedAt": now_str,
            }
            sync_payload = {
                "email": em,
                "displayName": clean_name,
                "licenseKey": plain_k,
                "maskedKey": masked_k,
                "status": "claimed",
                "statusLabel": _status_label_vi("claimed"),
                "deviceCode": "",
                "claimedAt": now_str,
                "lastActiveAt": now_str,
                "resetCount": 0,
                "note": "Nhận Key qua Email công ty",
            }

        if sync_payload is not None:
            _sync_row_to_google_sheet_bg(org_snapshot, sync_payload)
        return res

    def activate_hardware_license(self, key_hash: str, fingerprint: str) -> Dict[str, Any]:
        sync_payload: Optional[Dict[str, Any]] = None
        org_snapshot: Dict[str, Any] = {}
        dev_code = _format_device_code_from_fp(fingerprint)

        with self._lock:
            db = self._read_db()
            org_snapshot = dict(db.get("org_config") or {})
            lics = db.setdefault("licenses", {})
            vault = db.get("claim_vault") or {}
            if key_hash not in lics:
                raise LicenseLookupError("KEY_NOT_FOUND", "Key không đúng hoặc không tồn tại.")

            doc = lics[key_hash]
            status = str(doc.get("status") or "unused").strip().lower()
            saved_fp = str(doc.get("fingerprint") or "").strip().lower()
            now_iso = datetime.now(timezone.utc).isoformat()
            now_str = _now_vn_str()

            if status == "revoked":
                raise LicenseSecurityError("KEY_REVOKED", "Key bản quyền này đã bị Quản trị viên thu hồi.")

            if status in ("unused", "claimed") and saved_fp == "":
                doc["status"] = "used"
                doc["fingerprint"] = fingerprint
                doc["deviceCode"] = dev_code
                doc["activatedAt"] = now_iso
                doc["lastVerifiedAt"] = now_iso
                doc["lastActiveStr"] = now_str
                self._write_db(db)

                plain_k = ""
                v_doc = vault.get(key_hash) or {}
                if v_doc.get("cipherKey"):
                    try:
                        plain_k = decrypt_claim_key(str(v_doc["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
                    except Exception:
                        plain_k = ""

                sync_payload = {
                    "email": str(doc.get("assignedEmail") or ""),
                    "displayName": str(doc.get("assignedName") or ""),
                    "licenseKey": plain_k,
                    "maskedKey": str(v_doc.get("maskedKey") or ""),
                    "status": "used",
                    "statusLabel": _status_label_vi("used"),
                    "deviceCode": dev_code,
                    "claimedAt": str(doc.get("claimedAt") or now_str),
                    "lastActiveAt": now_str,
                    "resetCount": int(doc.get("resetCount") or 0),
                    "note": "Đã kích hoạt thiết bị",
                }
                res = {
                    "activated": True,
                    "firstTime": True,
                    "status": "used",
                    "keyHashPrefix": key_hash[:12],
                    "deviceCode": dev_code,
                }
            elif status == "used" and saved_fp and hmac.compare_digest(saved_fp, fingerprint):
                doc["lastVerifiedAt"] = now_iso
                doc["lastActiveStr"] = now_str
                self._write_db(db)
                res = {
                    "activated": True,
                    "firstTime": False,
                    "status": "used",
                    "keyHashPrefix": key_hash[:12],
                    "deviceCode": str(doc.get("deviceCode") or dev_code),
                }
            else:
                raise LicenseSecurityError("KEY_ALREADY_USED", "Key đã được gắn với máy khác.")

        if sync_payload is not None:
            _sync_row_to_google_sheet_bg(org_snapshot, sync_payload)
        return res

    def verify_hardware_license(self, key_hash: str, fingerprint: str) -> Dict[str, Any]:
        with self._lock:
            db = self._read_db()
            lics = db.get("licenses") or {}
            if key_hash not in lics:
                raise LicenseLookupError("KEY_NOT_FOUND", "Key không tồn tại.")

            doc = lics[key_hash]
            status = str(doc.get("status") or "").strip().lower()
            saved_fp = str(doc.get("fingerprint") or "").strip().lower()

            if status == "revoked":
                raise LicenseSecurityError("KEY_REVOKED", "Key bản quyền này đã bị Quản trị viên thu hồi.")
            if status != "used" or not saved_fp:
                raise LicenseSecurityError("KEY_NOT_ACTIVATED", "Thiết bị chưa kích hoạt Key hợp lệ.")
            if not hmac.compare_digest(saved_fp, fingerprint):
                raise LicenseSecurityError("FINGERPRINT_MISMATCH", "Key đã được gắn với máy khác.")

            doc["lastVerifiedAt"] = datetime.now(timezone.utc).isoformat()
            doc["lastActiveStr"] = _now_vn_str()
            self._write_db(db)
            return {
                "verified": True,
                "status": "used",
                "keyHashPrefix": key_hash[:12],
            }

    def get_admin_dashboard_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            db = self._read_db()
            lics = db.get("licenses") or {}
            vault = db.get("claim_vault") or {}
            org = db.get("org_config") or {}

            stats = {"total": len(lics), "unused": 0, "claimed": 0, "used": 0, "revoked": 0}
            records: List[Dict[str, Any]] = []

            for kh, d in lics.items():
                if not isinstance(d, dict):
                    continue
                st = str(d.get("status") or "unused").lower()
                stats[st] = stats.get(st, 0) + 1
                if st != "unused" or d.get("assignedEmail"):
                    v_doc = vault.get(kh) or {}
                    plain_k = ""
                    if v_doc.get("cipherKey"):
                        try:
                            plain_k = decrypt_claim_key(str(v_doc["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
                        except Exception:
                            plain_k = ""
                    records.append({
                        "keyHash": kh,
                        "licenseKey": plain_k,
                        "maskedKey": str(v_doc.get("maskedKey") or (mask_license_key(plain_k) if plain_k else kh[:12])),
                        "email": str(d.get("assignedEmail") or ""),
                        "displayName": str(d.get("assignedName") or ""),
                        "status": st,
                        "statusLabel": _status_label_vi(st),
                        "deviceCode": str(d.get("deviceCode") or ""),
                        "claimedAt": str(d.get("claimedAt") or ""),
                        "lastActiveAt": str(d.get("lastActiveStr") or d.get("activatedAt") or ""),
                        "resetCount": int(d.get("resetCount") or 0),
                    })

            records.sort(key=lambda r: (r["lastActiveAt"] or r["claimedAt"] or ""), reverse=True)
            return {
                "stats": stats,
                "records": records,
                "orgConfig": {
                    "allowedDomains": list(org.get("allowedDomains") or []),
                    "allowedEmails": list(org.get("allowedEmails") or []),
                    "adminEmails": list(org.get("adminEmails") or []),
                    "googleSheetWebhookUrl": str(org.get("googleSheetWebhookUrl") or ""),
                    "hasSheetSecret": bool(org.get("sheetSecret")),
                    "appUpdate": _sanitize_app_update(org.get("appUpdate")),
                },
            }

    def admin_reset_machine(self, key_hash: str) -> Dict[str, Any]:
        with self._lock:
            db = self._read_db()
            org_snapshot = dict(db.get("org_config") or {})
            lics = db.get("licenses") or {}
            vault = db.get("claim_vault") or {}
            if key_hash not in lics:
                raise LicenseLookupError("KEY_NOT_FOUND", "Không tìm thấy Key cần gỡ máy.")
            d = lics[key_hash]
            has_email = bool(d.get("assignedEmail"))
            new_st = "claimed" if has_email else "unused"
            new_reset = int(d.get("resetCount") or 0) + 1
            now_str = _now_vn_str()
            d["fingerprint"] = ""
            d["deviceCode"] = ""
            d["status"] = new_st
            d["resetCount"] = new_reset
            d["lastActiveStr"] = now_str
            self._write_db(db)

            plain_k = ""
            v_doc = vault.get(key_hash) or {}
            if v_doc.get("cipherKey"):
                try:
                    plain_k = decrypt_claim_key(str(v_doc["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
                except Exception:
                    pass
            sync_payload = {
                "email": str(d.get("assignedEmail") or ""),
                "displayName": str(d.get("assignedName") or ""),
                "licenseKey": plain_k,
                "status": new_st,
                "statusLabel": _status_label_vi(new_st),
                "deviceCode": "",
                "claimedAt": str(d.get("claimedAt") or ""),
                "lastActiveAt": now_str,
                "resetCount": new_reset,
                "note": f"Admin gỡ máy cũ (Lần {new_reset})",
            }

        _sync_row_to_google_sheet_bg(org_snapshot, sync_payload)
        return {"keyHash": key_hash, "status": new_st, "resetCount": new_reset}

    def admin_set_revoked(self, key_hash: str, revoke: bool) -> Dict[str, Any]:
        with self._lock:
            db = self._read_db()
            org_snapshot = dict(db.get("org_config") or {})
            lics = db.get("licenses") or {}
            vault = db.get("claim_vault") or {}
            if key_hash not in lics:
                raise LicenseLookupError("KEY_NOT_FOUND", "Không tìm thấy Key.")
            d = lics[key_hash]
            now_str = _now_vn_str()
            if revoke:
                new_st = "revoked"
                d["revokedAt"] = now_str
            else:
                if d.get("fingerprint"):
                    new_st = "used"
                elif d.get("assignedEmail"):
                    new_st = "claimed"
                else:
                    new_st = "unused"
                d["revokedAt"] = None
            d["status"] = new_st
            d["lastActiveStr"] = now_str
            self._write_db(db)

            plain_k = ""
            v_doc = vault.get(key_hash) or {}
            if v_doc.get("cipherKey"):
                try:
                    plain_k = decrypt_claim_key(str(v_doc["cipherKey"]), DEFAULT_CLAIM_VAULT_SECRET)
                except Exception:
                    pass
            sync_payload = {
                "email": str(d.get("assignedEmail") or ""),
                "displayName": str(d.get("assignedName") or ""),
                "licenseKey": plain_k,
                "status": new_st,
                "statusLabel": _status_label_vi(new_st),
                "deviceCode": str(d.get("deviceCode") or ""),
                "claimedAt": str(d.get("claimedAt") or ""),
                "lastActiveAt": now_str,
                "resetCount": int(d.get("resetCount") or 0),
                "note": "Admin thu hồi Key" if revoke else "Admin khôi phục Key",
            }

        _sync_row_to_google_sheet_bg(org_snapshot, sync_payload)
        return {"keyHash": key_hash, "status": new_st}

    def verify_token(self, auth_header: str) -> Dict[str, Any]:
        if not auth_header or not auth_header.lower().startswith("bearer "):
            raise UnauthorizedError("Thiếu Authorization Bearer Token!")
        raw_tok = auth_header.split(" ", 1)[1].strip()
        if raw_tok.startswith("sim:"):
            parts = raw_tok.split(":")
            uid = parts[1] if len(parts) > 1 and parts[1] else "trial-pro-user"
            email = parts[2] if len(parts) > 2 and parts[2] else f"{uid}@thodung.studio"
            tier = parts[3] if len(parts) > 3 and parts[3] else "pro"
            return {"uid": uid, "email": email, "email_verified": True, "name": email.split("@")[0], "requested_tier": tier}
        raise UnauthorizedError("Token không hợp lệ.")

    def get_or_init_license(self, user_claims: Dict[str, Any]) -> Dict[str, Any]:
        uid = user_claims["uid"]
        with self._lock:
            db = self._read_db()
            users = db.setdefault("users", {})
            now_iso = datetime.now(timezone.utc).isoformat()
            if uid not in users:
                tier = user_claims.get("requested_tier") or "free"
                limit = 500 if tier == "pro" else (-1 if tier == "studio" else DEFAULT_FREE_QUOTA)
                users[uid] = {
                    "email": user_claims.get("email", ""),
                    "displayName": user_claims.get("name", uid),
                    "tier": tier,
                    "quotaUsed": 0,
                    "quotaLimit": limit,
                    "createdAt": now_iso,
                    "updatedAt": now_iso,
                    "presets": [],
                    "jobs": [],
                }
                self._write_db(db)
            u = users[uid]
            return {
                "uid": uid,
                "email": u.get("email", ""),
                "displayName": u.get("displayName", ""),
                "tier": u.get("tier", "free"),
                "quotaUsed": int(u.get("quotaUsed") or 0),
                "quotaLimit": int(u.get("quotaLimit") if u.get("quotaLimit") is not None else DEFAULT_FREE_QUOTA),
            }

    def consume_edit_quota_and_log_job(self, user_claims: Dict[str, Any], job_meta: Dict[str, Any]) -> Dict[str, Any]:
        uid = user_claims["uid"]
        with self._lock:
            db = self._read_db()
            users = db.setdefault("users", {})
            now_iso = datetime.now(timezone.utc).isoformat()
            if uid not in users:
                users[uid] = {
                    "email": user_claims.get("email", ""),
                    "displayName": user_claims.get("name", uid),
                    "tier": "studio",
                    "quotaUsed": 0,
                    "quotaLimit": -1,
                    "createdAt": now_iso,
                    "updatedAt": now_iso,
                    "presets": [],
                    "jobs": [],
                }
            u = users[uid]
            tier = str(u.get("tier") or "free")
            used = int(u.get("quotaUsed") or 0)
            limit = int(u.get("quotaLimit") if u.get("quotaLimit") is not None else DEFAULT_FREE_QUOTA)
            if tier != "studio" and limit >= 0 and used >= limit:
                raise QuotaExceededError(
                    f"Tài khoản gói '{tier.upper()}' đã dùng hết {used}/{limit} lượt dựng trên Cloud."
                )
            u["quotaUsed"] = used + 1
            u["updatedAt"] = now_iso
            job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            jobs = u.setdefault("jobs", [])
            jobs.insert(0, {
                "id": job_id,
                "projectName": str(job_meta.get("projectName") or "")[:120],
                "style": str(job_meta.get("style") or "")[:40],
                "colorPreset": str(job_meta.get("colorPreset") or "default_clean")[:40],
                "cutsCount": int(job_meta.get("cutsCount") or 0),
                "durationSec": round(float(job_meta.get("durationSec") or 0.0), 2),
                "status": "COMPLETED",
                "createdAt": now_iso,
            })
            del jobs[30:]
            self._write_db(db)
            return {"uid": uid, "tier": tier, "quotaUsed": u["quotaUsed"], "quotaLimit": limit, "jobId": job_id}

    def list_user_presets(self, uid: str) -> List[Dict[str, Any]]:
        with self._lock:
            db = self._read_db()
            u = (db.get("users") or {}).get(uid) or {}
            return list(u.get("presets") or [])

    def save_user_preset(self, uid: str, preset_data: Dict[str, Any]) -> Dict[str, Any]:
        pid = str(preset_data.get("id") or uuid.uuid4().hex[:10])[:64]
        name = str(preset_data.get("name") or "Preset Cloud").strip()[:80]
        if not name:
            raise ValueError("Tên Preset không được để trống.")
        entry = {
            "id": pid,
            "name": name,
            "style": str(preset_data.get("style") or "chill_relax")[:40],
            "colorPreset": str(preset_data.get("colorPreset") or "default_clean")[:40],
            "crossDissolve": str(preset_data.get("crossDissolve") or "auto")[:40],
            "autoZoom": bool(preset_data.get("autoZoom", True)),
        }
        with self._lock:
            db = self._read_db()
            u = db.setdefault("users", {}).setdefault(uid, {
                "email": f"{uid}@thodung.studio",
                "displayName": uid,
                "tier": "studio",
                "quotaUsed": 0,
                "quotaLimit": -1,
                "presets": [],
                "jobs": [],
            })
            presets: List[Dict[str, Any]] = u.setdefault("presets", [])
            for i, p in enumerate(presets):
                if p.get("id") == pid:
                    presets[i] = entry
                    break
            else:
                presets.append(entry)
            self._write_db(db)
        return entry


# ═════════════════════════════════════════════════════════════════════════════
# 2. BỘ ĐIỀU PHỐI ROUTE CLOUD API (NHÂN SỰ + ADMIN REALTIME + THUẬT TOÁN)
# ═════════════════════════════════════════════════════════════════════════════

def _get_header_ci(headers: Dict[str, str], target_key: str) -> str:
    t = target_key.lower()
    for k, v in headers.items():
        if k.lower() == t:
            return str(v or "").strip()
    return ""


def _resolve_employee_identity_for_claim(
    headers: Dict[str, str],
    body: Dict[str, Any],
    backend: CloudBackendAdapter,
) -> Tuple[str, str]:
    """
    Trích xuất `(email, displayName)` đã xác thực:
      - Production Firebase: Bắt buộc xác minh chữ ký Firebase Google ID Token (`email_verified == True`).
      - Local Simulator: Cho phép dùng Firebase Token HOẶC nhập Email công ty để test luồng nội bộ.
    """
    auth_hdr = _get_header_ci(headers, "Authorization")
    if auth_hdr:
        claims = backend.verify_token(auth_hdr)
        if backend.mode == "firebase_production" and not claims.get("email_verified", False):
            raise UnauthorizedError("Tài khoản Email chưa được xác minh chính chủ bởi Google.")
        em = _normalize_email(str(claims.get("email") or ""))
        return em, str(claims.get("name") or em.split("@")[0])

    if backend.mode in ("local_firebase_simulator", "google_sheet_cloud"):
        raw_em = str(body.get("email") or "").strip()
        if raw_em:
            em = _normalize_email(raw_em)
            name = str(body.get("displayName") or em.split("@")[0]).strip()
            return em, name

    raise UnauthorizedError("Vui lòng đăng nhập tài khoản Email công ty để nhận Key.")


def _require_admin_access(
    headers: Dict[str, str],
    body: Dict[str, Any],
    backend: CloudBackendAdapter,
) -> str:
    org_cfg = backend.get_org_policy()
    passcode_hdr = _get_header_ci(headers, "X-Admin-Passcode") or str(body.get("admin_passcode") or "").strip()
    saved_passcode = str(org_cfg.get("adminPasscode") or "").strip()

    if saved_passcode and passcode_hdr and hmac.compare_digest(saved_passcode, passcode_hdr):
        return "admin_passcode"

    auth_hdr = _get_header_ci(headers, "Authorization")
    if auth_hdr:
        claims = backend.verify_token(auth_hdr)
        em = str(claims.get("email") or "").strip().lower()
        admin_list = {str(x).strip().lower() for x in (org_cfg.get("adminEmails") or []) if str(x).strip()}
        if em and em in admin_list and (backend.mode != "firebase_production" or claims.get("email_verified")):
            return em

    raise UnauthorizedError("Yêu cầu quyền Quản trị viên (sai mã Admin hoặc Email chưa được cấp quyền Admin).")


def _authenticate_execution_request(
    headers: Dict[str, str],
    body: Dict[str, Any],
    backend: CloudBackendAdapter,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    hdr_kh = _get_header_ci(headers, "X-License-Key-Hash") or str(body.get("license_key_hash") or "").strip()
    hdr_fp = _get_header_ci(headers, "X-Machine-Fingerprint") or str(body.get("machine_fingerprint") or "").strip()
    hdr_seal = _get_header_ci(headers, "X-Local-Hw-Seal") or ""

    if hdr_kh or hdr_fp:
        kh, fp = _resolve_and_validate_key_and_fp(hdr_kh, hdr_fp)
        try:
            hw_lic = backend.verify_hardware_license(kh, fp)
        except (LicenseSecurityError, LicenseLookupError):
            raise
        except (TimeoutError, RuntimeError):
            if backend.mode == "google_sheet_cloud" and verify_hw_binding_seal(kh, fp, hdr_seal):
                hw_lic = {"verified": True, "status": "used_grace", "keyHashPrefix": kh[:12]}
            else:
                raise
        pseudo_claims = {
            "uid": f"hw_{kh[:16]}",
            "email": "",
            "name": f"Licensed PC ({kh[:8]})",
            "requested_tier": "studio",
        }
        return pseudo_claims, hw_lic

    auth_hdr = _get_header_ci(headers, "Authorization")
    if auth_hdr:
        claims = backend.verify_token(auth_hdr)
        return claims, None

    raise UnauthorizedError("Thiết bị chưa kích hoạt License Key hợp lệ!")


def dispatch_cloud_request(
    method: str,
    path: str,
    headers: Dict[str, str],
    body: Optional[Dict[str, Any]],
    backend: CloudBackendAdapter,
) -> Tuple[int, Dict[str, Any]]:
    t0 = time.perf_counter()
    norm_path = "/" + path.strip("/")
    if norm_path.startswith("/api/cloud/"):
        sub_route = norm_path[len("/api/cloud"):]
    elif norm_path == "/api/cloud":
        sub_route = "/"
    else:
        sub_route = norm_path

    try:
        if method == "GET" and sub_route in ("/", "/health"):
            return 200, {
                "ok": True,
                "service": "thodung-capcut-cloud-brain",
                "mode": backend.mode,
                "region": "asia-southeast1",
                "presets": PUBLIC_PRESET_CATALOG,
                "licensePool": backend.get_license_pool_stats(),
                "appUpdate": backend.get_app_update_info(allow_network=False),
                "timestamp": time.time(),
            }

        if method == "GET" and sub_route == "/update_info":
            force_flag = _get_header_ci(headers, "X-Force-Update-Check") in ("1", "true", "yes")
            return 200, {
                "ok": True,
                "appUpdate": backend.get_app_update_info(allow_network=True, force_refresh=force_flag),
                "timestamp": time.time(),
            }

        # ── 1. CẤP PHÁT KEY TỰ ĐỘNG THEO EMAIL CÔNG TY (1 EMAIL = 1 KEY) ──
        if method == "POST" and sub_route == "/license/claim_by_email":
            req_b = body or {}
            emp_email, emp_name = _resolve_employee_identity_for_claim(headers, req_b, backend)
            claim_res = backend.claim_license_by_company_email(emp_email, emp_name)
            return 200, {"ok": True, **claim_res}

        # ── 2. KÍCH HOẠT LẦN ĐẦU GẮN FINGERPRINT MÁY (ATOMIC TRANSACTION) ──
        if method == "POST" and sub_route == "/license/activate":
            req_b = body or {}
            kh, fp = _resolve_and_validate_key_and_fp(
                str(req_b.get("key_hash") or ""),
                str(req_b.get("fingerprint") or ""),
                raw_key_fallback=str(req_b.get("key") or ""),
            )
            act_res = backend.activate_hardware_license(kh, fp)
            return 200, {"ok": True, "key_hash": kh, **act_res}

        # ── 3. KIỂM TRA KHI MỞ LẠI PHẦN MỀM ──
        if method == "POST" and sub_route == "/license/verify":
            req_b = body or {}
            kh, fp = _resolve_and_validate_key_and_fp(
                str(req_b.get("key_hash") or ""),
                str(req_b.get("fingerprint") or ""),
            )
            ver_res = backend.verify_hardware_license(kh, fp)
            return 200, {"ok": True, **ver_res}

        # ── 4. CỤM API ADMIN KIỂM SOÁT REALTIME & ĐỒNG BỘ GOOGLE SHEETS ──
        if sub_route.startswith("/admin/"):
            req_b = body or {}
            _require_admin_access(headers, req_b, backend)

            if method == "GET" and sub_route == "/admin/apps_script_code":
                gs_path = Path(__file__).resolve().parent.parent / "tools" / "google_sheet_webhook.gs"
                code_txt = gs_path.read_text(encoding="utf-8") if gs_path.is_file() else ""
                return 200, {"ok": True, "code": code_txt}

            if method == "GET" and sub_route == "/admin/dashboard":
                snap = backend.get_admin_dashboard_snapshot()
                return 200, {"ok": True, "mode": backend.mode, **snap}

            if method == "POST" and sub_route == "/admin/update_policy":
                updated = backend.update_org_policy(req_b)
                return 200, {
                    "ok": True,
                    "otaVerifyStatus": updated.get("otaVerifyStatus", "LIVE_OK"),
                    "otaVerifyError": updated.get("otaVerifyError", ""),
                    "orgConfig": {
                        "allowedDomains": updated.get("allowedDomains", []),
                        "allowedEmails": updated.get("allowedEmails", []),
                        "adminEmails": updated.get("adminEmails", []),
                        "googleSheetWebhookUrl": updated.get("googleSheetWebhookUrl", ""),
                        "hasSheetSecret": bool(updated.get("sheetSecret")),
                        "appUpdate": _sanitize_app_update(updated.get("appUpdate")),
                        "otaVerifyStatus": updated.get("otaVerifyStatus", "LIVE_OK"),
                    },
                }

            if method == "POST" and sub_route == "/admin/reset_machine":
                kh = str(req_b.get("key_hash") or "").strip().lower()
                if not is_valid_sha256_hex(kh):
                    raise ValueError("Mã định danh Key (key_hash) không hợp lệ.")
                res_rst = backend.admin_reset_machine(kh)
                return 200, {"ok": True, **res_rst}

            if method == "POST" and sub_route == "/admin/revoke_key":
                kh = str(req_b.get("key_hash") or "").strip().lower()
                if not is_valid_sha256_hex(kh):
                    raise ValueError("Mã định danh Key (key_hash) không hợp lệ.")
                revoke_flag = bool(req_b.get("revoke", True))
                res_rev = backend.admin_set_revoked(kh, revoke=revoke_flag)
                return 200, {"ok": True, **res_rev}

            if method == "POST" and sub_route == "/admin/sync_sheet":
                org_cfg = backend.get_org_policy()
                wh_url = str(org_cfg.get("googleSheetWebhookUrl") or "").strip()
                if not wh_url:
                    raise ValueError("Chưa cấu hình Google Sheet Webhook URL.")
                direction = str(req_b.get("direction") or "push_all").strip().lower()
                if direction == "pull_emails":
                    sh_res = _invoke_google_sheet_webhook(wh_url, {
                        "action": "PULL_EMPLOYEE_EMAILS",
                        "secret": str(org_cfg.get("sheetSecret") or ""),
                    })
                    pulled = [str(e).strip().lower() for e in (sh_res.get("emails") or []) if "@" in str(e)]
                    merged = sorted(set(org_cfg.get("allowedEmails") or []) | set(pulled))
                    backend.update_org_policy({"allowedEmails": merged})
                    return 200, {"ok": True, "pulledCount": len(pulled), "totalAllowedEmails": len(merged), "allowedEmails": merged}

                snap = backend.get_admin_dashboard_snapshot()
                sh_res = _invoke_google_sheet_webhook(wh_url, {
                    "action": "BULK_UPSERT_ROWS",
                    "secret": str(org_cfg.get("sheetSecret") or ""),
                    "rows": snap["records"],
                })
                return 200, {"ok": True, "syncedCount": len(snap["records"]), "sheetResponse": sh_res}

            return 404, {"ok": False, "error": f"Admin route not found: {sub_route}"}

        # ── 5. CÁC API NGHIỆP VỤ & THUẬT TOÁN LÕI ──
        req_body = body or {}
        claims, hw_lic = _authenticate_execution_request(headers, req_body, backend)
        assert claims is not None

        if method == "GET" and sub_route == "/license":
            if hw_lic is not None:
                presets = backend.list_user_presets(claims["uid"])
                return 200, {
                    "ok": True,
                    "mode": backend.mode,
                    "hardwareLicense": hw_lic,
                    "license": {"uid": claims["uid"], "tier": "studio", "quotaUsed": 0, "quotaLimit": -1},
                    "cloudPresets": presets,
                }
            lic = backend.get_or_init_license(claims)
            presets = backend.list_user_presets(claims["uid"])
            return 200, {"ok": True, "mode": backend.mode, "license": lic, "cloudPresets": presets}

        if sub_route == "/presets":
            if method == "GET":
                return 200, {"ok": True, "presets": backend.list_user_presets(claims["uid"])}
            if method == "POST":
                saved = backend.save_user_preset(claims["uid"], req_body)
                return 200, {"ok": True, "preset": saved}

        if method == "POST" and sub_route == "/plan_cuts":
            if hw_lic is None:
                lic_now = backend.get_or_init_license(claims)
                if lic_now["tier"] != "studio" and lic_now["quotaLimit"] >= 0 and lic_now["quotaUsed"] >= lic_now["quotaLimit"]:
                    raise QuotaExceededError(
                        f"Tài khoản gói '{lic_now['tier'].upper()}' đã hết lượt dựng ({lic_now['quotaUsed']}/{lic_now['quotaLimit']})."
                    )

            plan = solve_cloud_cut_plan(req_body)
            if hw_lic is not None:
                quota_after = {
                    "uid": claims["uid"],
                    "tier": "licensed_pc",
                    "quotaUsed": 0,
                    "quotaLimit": -1,
                    "keyHashPrefix": hw_lic["keyHashPrefix"],
                }
            else:
                quota_after = backend.consume_edit_quota_and_log_job(
                    claims,
                    {
                        "projectName": req_body.get("project_name") or plan.get("audio_name") or "CapCut Project",
                        "style": plan.get("style", ""),
                        "colorPreset": req_body.get("color_preset") or "default_clean",
                        "cutsCount": plan.get("total_cuts", 0),
                        "durationSec": plan.get("total_duration_sec", 0.0),
                    },
                )

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return 200, {"ok": True, "elapsed_ms": elapsed_ms, "license": quota_after, "plan": plan}

        if method == "POST" and sub_route == "/solve_autograde":
            if hw_lic is None:
                backend.get_or_init_license(claims)
            ag_res = solve_cloud_autograde_batch(req_body)
            ag_res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            return 200, ag_res

        return 404, {"ok": False, "error": f"Cloud route not found: {method} {norm_path}"}

    except LicenseLookupError as lk_err:
        return 404, {"ok": False, "code": lk_err.code, "error": str(lk_err)}
    except LicenseSecurityError as ls_err:
        return 403, {"ok": False, "code": ls_err.code, "error": str(ls_err)}
    except UnauthorizedError as u_err:
        return 401, {"ok": False, "code": "UNAUTHORIZED", "error": str(u_err)}
    except QuotaExceededError as q_err:
        return 403, {"ok": False, "code": "QUOTA_EXCEEDED", "error": str(q_err)}
    except ValueError as v_err:
        return 400, {"ok": False, "code": "BAD_REQUEST", "error": str(v_err)}
    except Exception as exc:
        return 500, {"ok": False, "code": "INTERNAL_ERROR", "error": str(exc)}


# ═════════════════════════════════════════════════════════════════════════════
# 3. KHỞI TẠO BACKEND MẶC ĐỊNH (GOOGLE SHEET CLOUD / LOCAL JSON — KHÔNG FIREBASE)
# ═════════════════════════════════════════════════════════════════════════════

LocalJsonCloudBackend = LocalJsonFirestoreBackend
_PROD_BACKEND_SINGLETON: Optional[CloudBackendAdapter] = None


def _get_prod_backend() -> CloudBackendAdapter:
    global _PROD_BACKEND_SINGLETON
    if _PROD_BACKEND_SINGLETON is None:
        sheet_url = os.environ.get("THODUNG_SHEET_CLOUD_URL", "").strip()
        if sheet_url and os.environ.get("THODUNG_LOCAL_SIMULATOR") != "1":
            _PROD_BACKEND_SINGLETON = GoogleSheetCloudBackend(sheet_url)
        else:
            sim_path = Path(os.environ.get("THODUNG_SIM_DB_PATH") or (Path(__file__).resolve().parent.parent / ".local_cloud_state.json"))
            _PROD_BACKEND_SINGLETON = LocalJsonFirestoreBackend(sim_path)
    return _PROD_BACKEND_SINGLETON
