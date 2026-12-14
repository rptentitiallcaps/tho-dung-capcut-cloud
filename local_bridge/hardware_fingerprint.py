# -*- coding: utf-8 -*-
"""
hardware_fingerprint.py — Trích xuất dấu vân tay phần cứng máy trạm (Machine Fingerprint)
=========================================================================================
Nguyên tắc bảo mật:
  - Luôn đọc trực tiếp từ phần cứng / Windows Registry gốc mỗi lần khởi động & mỗi lần chạy lệnh dựng
    (KHÔNG bao giờ đọc lại fingerprint từ file cấu hình lưu trên ổ cứng — chống copy thư mục sang máy khác).
  - Kết hợp 4 định danh vật lý bất biến trên cùng 1 máy Windows:
      1. `HKLM\\SOFTWARE\\Microsoft\\Cryptography -> MachineGuid`
      2. `HKLM\\HARDWARE\\Description\\System\\CentralProcessor\\0 -> ProcessorNameString + Identifier`
      3. `HKLM\\HARDWARE\\DESCRIPTION\\System\\BIOS -> BaseBoardProduct + SystemProductName + BIOSVendor`
      4. `GetVolumeInformationW` Serial Number của ổ hệ thống (`SystemDrive`, thường là `C:\\`)
  - Băm một chiều bằng `SHA-256` kèm salt miền (`THODUNG_HW_FP_V1|...`) thành chuỗi 64-hex:
    không lộ thông tin nhạy cảm của máy người dùng lên Cloud nhưng đảm bảo duy nhất trên từng thiết bị.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import platform
import uuid
from typing import List


def _read_winreg_str(root_key: int, subkey: str, value_name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg
        access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0x0100)
        with winreg.OpenKey(root_key, subkey, 0, access) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return str(val or "").strip()
    except Exception:
        return ""


def _get_system_volume_serial() -> str:
    if os.name != "nt":
        return ""
    try:
        sys_drive = os.environ.get("SystemDrive", "C:")
        if not sys_drive.endswith("\\"):
            sys_drive += "\\"
        vol_serial = ctypes.c_ulong(0)
        max_comp_len = ctypes.c_ulong(0)
        fs_flags = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(sys_drive),
            None,
            0,
            ctypes.byref(vol_serial),
            ctypes.byref(max_comp_len),
            ctypes.byref(fs_flags),
            None,
            0,
        )
        if ok and vol_serial.value:
            return f"{vol_serial.value:08X}"
    except Exception:
        pass
    return ""


def compute_live_machine_fingerprint() -> str:
    """
    Tính toán trực tiếp SHA-256 Machine Fingerprint (64 ký tự hex chữ thường) của thiết bị hiện tại.
    Lưu ý: Nếu biến môi trường `THODUNG_TEST_OVERRIDE_HW_SEED` được đặt (CHỈ phục vụ bộ test tự động
    mô phỏng 2 máy tính khác nhau), hàm sẽ băm từ seed mô phỏng đó.
    """
    test_seed = os.environ.get("THODUNG_TEST_OVERRIDE_HW_SEED", "").strip()
    if test_seed:
        return hashlib.sha256(f"THODUNG_HW_TEST_V1|{test_seed}".encode("utf-8")).hexdigest()

    parts: List[str] = []
    if os.name == "nt":
        try:
            import winreg
            hklm = winreg.HKEY_LOCAL_MACHINE
            machine_guid = _read_winreg_str(hklm, r"SOFTWARE\Microsoft\Cryptography", "MachineGuid")
            cpu_name = _read_winreg_str(hklm, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
            cpu_id = _read_winreg_str(hklm, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "Identifier")
            board_prod = _read_winreg_str(hklm, r"HARDWARE\DESCRIPTION\System\BIOS", "BaseBoardProduct")
            sys_prod = _read_winreg_str(hklm, r"HARDWARE\DESCRIPTION\System\BIOS", "SystemProductName")
            bios_vendor = _read_winreg_str(hklm, r"HARDWARE\DESCRIPTION\System\BIOS", "BIOSVendor")
            vol_sn = _get_system_volume_serial()
            parts.extend([machine_guid, cpu_name, cpu_id, board_prod, sys_prod, bios_vendor, vol_sn])
        except Exception:
            pass

    if not any(parts):
        parts = [platform.system(), platform.machine(), platform.processor(), str(uuid.getnode())]

    canonical_hw = "|".join(p.strip().upper() for p in parts)
    return hashlib.sha256(f"THODUNG_HW_FP_V1|{canonical_hw}".encode("utf-8")).hexdigest()


def get_device_display_code(fingerprint_hex: str = "") -> str:
    """Sinh mã hiển thị ngắn gọn trên giao diện (`HW-XXXX-XXXX`) mà không làm lộ chuỗi fingerprint thật."""
    fp = fingerprint_hex or compute_live_machine_fingerprint()
    disp_digest = hashlib.sha256(f"THODUNG_DISPLAY_ID|{fp}".encode("utf-8")).hexdigest().upper()
    return f"HW-{disp_digest[0:4]}-{disp_digest[4:8]}"

