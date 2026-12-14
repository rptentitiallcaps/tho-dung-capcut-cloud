#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hot_sync_daemon.py — Tiến trình ngầm đồng bộ nóng (Hot-Sync) cho CapCut PC
==========================================================================
Giám sát thư mục Draft đang mở trong CapCut. Ngay khi người dùng bấm
'Menu -> Quay lại trang chủ' (làm CapCut flush bộ nhớ RAM cũ ra đĩa và xoá `.locked`),
tiến trình này tự động ghi đè lại bản dựng mới từ `.auto_edit_staged` chỉ trong 0.2 giây,
giúp người dùng mở lại project thấy ngay toàn bộ cảnh mới mà KHÔNG cần tắt CapCut.
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path


def _safe_exists(p: Path) -> bool:
    try:
        return p.exists()
    except OSError:
        return False


def run_hot_sync(draft_dir_str: str, timeout_sec: float = 600.0) -> None:
    t = Path(draft_dir_str)
    s = t / ".auto_edit_staged"
    lock = t / ".locked"
    if not _safe_exists(s) or not _safe_exists(s / "draft_content.json"):
        return

    pid_file = s / "daemon.pid"
    my_token = f"{os.getpid()}_{int(time.time() * 1000)}"
    try:
        pid_file.write_text(my_token, encoding="utf-8")
    except Exception:
        pass

    def _is_superseded() -> bool:
        if not _safe_exists(s) or not _safe_exists(pid_file):
            return True
        try:
            return pid_file.read_text(encoding="utf-8").strip() != my_token
        except Exception:
            return True

    def _restore() -> None:
        if _is_superseded():
            return
        for f in s.iterdir():
            if f.is_file() and f.name not in ("project.json", "target_timeline.txt", "daemon.pid"):
                try:
                    shutil.copy2(f, t / f.name)
                except Exception:
                    pass
        tl_root = t / "Timelines"
        if _safe_exists(tl_root) and _safe_exists(s / "draft_content.json"):
            if _safe_exists(s / "project.json"):
                try:
                    shutil.copy2(s / "project.json", tl_root / "project.json")
                    shutil.copy2(s / "project.json", tl_root / "project.json.bak")
                except Exception:
                    pass
            target_tl_name = ""
            if _safe_exists(s / "target_timeline.txt"):
                try:
                    target_tl_name = (s / "target_timeline.txt").read_text(encoding="utf-8").strip()
                except Exception:
                    target_tl_name = ""
            if target_tl_name:
                tl_dir = tl_root / target_tl_name
                try:
                    tl_dir.mkdir(parents=True, exist_ok=True)
                    for n in (
                        "draft_content.json",
                        "draft_content.json.bak",
                        "draft_info.json",
                        "template-2.tmp",
                        "template.tmp",
                    ):
                        try:
                            shutil.copy2(s / "draft_content.json", tl_dir / n)
                        except Exception:
                            pass
                except Exception:
                    pass
            staged_tls_dir = s / "Timelines"
            if _safe_exists(staged_tls_dir):
                for st_tl in staged_tls_dir.iterdir():
                    try:
                        if st_tl.is_dir() and _safe_exists(st_tl / "draft_content.json"):
                            dst_tl = tl_root / st_tl.name
                            dst_tl.mkdir(parents=True, exist_ok=True)
                            for n in (
                                "draft_content.json",
                                "draft_content.json.bak",
                                "draft_info.json",
                                "template-2.tmp",
                                "template.tmp",
                            ):
                                try:
                                    shutil.copy2(st_tl / "draft_content.json", dst_tl / n)
                                except Exception:
                                    pass
                    except Exception:
                        pass
            # Luôn ép timeline_layout.json về 1 dock duy nhất
            try:
                if _safe_exists(tl_root / "project.json"):
                    p_data = json.loads((tl_root / "project.json").read_text(encoding="utf-8", errors="replace"))
                    active_tls = [x for x in p_data.get("timelines", []) if not x.get("is_marked_delete") and x.get("id")]
                    layout_obj = {
                        "dockItems": [
                            {
                                "dockIndex": 0,
                                "ratio": 1,
                                "timelineIds": [str(x["id"]) for x in active_tls],
                                "timelineNames": [str(x.get("name") or f"Dòng thời gian {i+1:02d}") for i, x in enumerate(active_tls)],
                            }
                        ],
                        "layoutOrientation": 1,
                    }
                    (t / "timeline_layout.json").write_text(json.dumps(layout_obj, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass

    # Chỉ ghi khi CapCut KHÔNG giữ khóa .locked để tránh làm CapCut tách đôi khung Timeline
    if not _safe_exists(lock):
        _restore()

    unlocked_once = not _safe_exists(lock)
    restored_count = 1 if unlocked_once else 0
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _is_superseded():
            break
        staged_dc = s / "draft_content.json"
        if not _safe_exists(staged_dc):
            break
        try:
            expected_sz = staged_dc.stat().st_size
        except Exception:
            break
        dc_file = t / "draft_content.json"
        cur_sz = dc_file.stat().st_size if _safe_exists(dc_file) else 0
        is_locked_now = _safe_exists(lock)
        if not is_locked_now:
            if not unlocked_once:
                time.sleep(0.35)
                _restore()
                unlocked_once = True
                restored_count += 1
            elif cur_sz < expected_sz * 0.85 and restored_count < 3:
                time.sleep(0.25)
                _restore()
                restored_count += 1
        elif unlocked_once and restored_count > 0:
            # Người dùng đã mở lại Project sau khi đồng bộ -> dọn dẹp staged và kết thúc daemon
            shutil.rmtree(s, ignore_errors=True)
            break
        time.sleep(0.30)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_hot_sync(sys.argv[1])
