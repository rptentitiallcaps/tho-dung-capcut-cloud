# -*- coding: utf-8 -*-
"""
license_crypto.py — Chuẩn hoá, Băm SHA-256 & Mã hoá Kho Cấp Phát (AEAD) cho Bản Quyền Thợ Dựng
===============================================================================================
Quy ước bảo mật 2 tầng:
  1. Tầng Kiểm Tra Thiết Bị (`licenses/{keyHash}`):
     - Định dạng chuẩn: `TD-XXXX-XXXX-XXXX-XXXX` (bảng 32 ký tự không nhầm lẫn `0/O/1/I`, 80-bit CSPRNG).
     - Chỉ lưu `keyHash = sha256(normalized_key)` làm Document ID, không lưu chuỗi key gốc.
  2. Tầng Cấp Phát Nội Bộ Theo Email (`claim_vault/{keyHash}` — Server-only):
     - Mã hoá đối xứng có xác thực toàn vẹn (AEAD: `AES-CTR/SHA256-Stream + HMAC-SHA256`) bằng `CLAIM_SECRET`.
     - Chỉ giải mã trên RAM của Cloud Function đúng khoảnh khắc nhân sự xác thực Email công ty hợp lệ.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
from typing import Optional

KEY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
KEY_PREFIX = "TD"
_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}$")

DEFAULT_CLAIM_VAULT_SECRET = os.environ.get(
    "THODUNG_CLAIM_VAULT_SECRET",
    "thodung-enterprise-claim-vault-key-2026-v1",
)


def is_valid_sha256_hex(val: str) -> bool:
    """Kiểm tra chuỗi có đúng định dạng SHA-256 hex 64 ký tự chữ thường hay không."""
    return bool(val and isinstance(val, str) and _SHA256_HEX_RE.match(val.strip()))


def generate_random_license_key() -> str:
    """
    Sinh 1 License Key ngẫu nhiên mật mã học (`secrets.choice` / `os.urandom`),
    hoàn toàn không tuần tự, định dạng `TD-XXXX-XXXX-XXXX-XXXX` (80-bit entropy).
    """
    groups = ["".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(4)]
    return f"{KEY_PREFIX}-" + "-".join(groups)


def normalize_license_key(raw_key: str) -> Optional[str]:
    """
    Chuẩn hoá chuỗi key người dùng nhập vào về dạng chính tắc `TD-XXXX-XXXX-XXXX-XXXX`.
    Trả về `None` ngay lập tức nếu sai độ dài hoặc chứa ký tự không hợp lệ.
    """
    if not raw_key or not isinstance(raw_key, str):
        return None
    cleaned = re.sub(r"[\s\-_]+", "", raw_key).upper()
    if cleaned.startswith(KEY_PREFIX) and len(cleaned) == 18:
        body = cleaned[2:]
    elif len(cleaned) == 16:
        body = cleaned
    else:
        return None

    if any(ch not in KEY_ALPHABET for ch in body):
        return None
    return f"{KEY_PREFIX}-{body[0:4]}-{body[4:8]}-{body[8:12]}-{body[12:16]}"


def hash_license_key(raw_key: str) -> Optional[str]:
    """Chuẩn hoá License Key và băm một chiều bằng SHA-256 (trả về 64 ký tự hex chữ thường)."""
    norm = normalize_license_key(raw_key)
    if not norm:
        return None
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def mask_license_key(raw_key: str) -> str:
    """Che bớt phần giữa của key để hiển thị an toàn trên UI (`TD-XXXX-****-****-XXXX`)."""
    norm = normalize_license_key(raw_key)
    if not norm:
        return "TD-****-****-****-****"
    parts = norm.split("-")
    return f"{parts[0]}-{parts[1]}-****-****-{parts[4]}"


def _derive_enc_mac_keys(secret: str) -> tuple[bytes, bytes]:
    master = hashlib.sha256(f"thodung-vault-master::{secret}".encode("utf-8")).digest()
    enc_key = hmac.new(master, b"enc-stream-v1", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac-auth-v1", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream_xor(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    out = bytearray(len(data))
    block_idx = 0
    pos = 0
    while pos < len(data):
        blk = hmac.new(enc_key, nonce + block_idx.to_bytes(4, "big"), hashlib.sha256).digest()
        take = min(len(blk), len(data) - pos)
        for i in range(take):
            out[pos + i] = data[pos + i] ^ blk[i]
        pos += take
        block_idx += 1
    return bytes(out)


def encrypt_claim_key(plain_key: str, secret: str = DEFAULT_CLAIM_VAULT_SECRET) -> str:
    """Mã hoá có xác thực (Encrypt-then-MAC) chuỗi License Key để lưu trong `claim_vault` trên Server."""
    norm = normalize_license_key(plain_key)
    if not norm:
        raise ValueError("License Key không hợp lệ để mã hoá vào claim_vault.")
    enc_key, mac_key = _derive_enc_mac_keys(secret)
    nonce = os.urandom(16)
    ciphertext = _keystream_xor(norm.encode("utf-8"), enc_key, nonce)
    tag = hmac.new(mac_key, b"v1" + nonce + ciphertext, hashlib.sha256).digest()
    return "v1." + base64.urlsafe_b64encode(nonce + ciphertext + tag).decode("ascii")


def decrypt_claim_key(token: str, secret: str = DEFAULT_CLAIM_VAULT_SECRET) -> str:
    """Giải mã và kiểm tra chữ ký HMAC-SHA256 của License Key từ `claim_vault` trên RAM Server."""
    if not token or not isinstance(token, str) or not token.startswith("v1."):
        raise ValueError("Định dạng bản mã claim_vault không hợp lệ.")
    raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    if len(raw) < 16 + 19 + 32:
        raise ValueError("Bản mã claim_vault bị cắt cụt.")
    nonce = raw[:16]
    ciphertext = raw[16:-32]
    tag = raw[-32:]
    enc_key, mac_key = _derive_enc_mac_keys(secret)
    expected_tag = hmac.new(mac_key, b"v1" + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise PermissionError("Sai khóa bí mật CLAIM_VAULT_SECRET hoặc dữ liệu đã bị can thiệp!")
    plain = _keystream_xor(ciphertext, enc_key, nonce).decode("utf-8")
    norm = normalize_license_key(plain)
    if not norm:
        raise ValueError("Dữ liệu sau giải mã không phải License Key chuẩn.")
    return norm


def compute_hw_binding_seal(key_hash: str, fingerprint: str) -> str:
    """
    Tạo chữ ký ràng buộc phần cứng cục bộ (`HMAC-SHA256(key_hash + fingerprint)`):
      - Tuyệt đối không lưu `fingerprint` dạng rõ ra đĩa.
      - Nếu sao chép thư mục sang máy khác (`fingerprint` mới khác), `hw_seal` lập tức sai -> CHẶN 100%.
      - Cho phép đúng thiết bị chính chủ đã kích hoạt duy trì phiên làm việc mượt mà khi đường truyền
        tới Google Sheet Cloud gặp nghẽn tạm thời (nhưng vẫn khóa ngay lập tức khi Cloud phản hồi 403/404).
    """
    kh = (key_hash or "").strip().lower()
    fp = (fingerprint or "").strip().lower()
    if not is_valid_sha256_hex(kh) or not is_valid_sha256_hex(fp):
        return ""
    seal_key = hashlib.sha256(f"thodung-hw-binding-seal-v1::{DEFAULT_CLAIM_VAULT_SECRET}".encode("utf-8")).digest()
    return hmac.new(seal_key, f"{kh}:{fp}".encode("utf-8"), hashlib.sha256).hexdigest()


def verify_hw_binding_seal(key_hash: str, fingerprint: str, given_seal: str) -> bool:
    expected = compute_hw_binding_seal(key_hash, fingerprint)
    clean_given = (given_seal or "").strip().lower()
    return bool(expected and clean_given and hmac.compare_digest(expected, clean_given))
