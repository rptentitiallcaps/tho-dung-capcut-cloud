#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
narrative_edit.py — Động cơ dựng phim kể chuyện & đa góc máy cho Thợ Dựng (DaVinci Resolve v3.6)
================================================================================================
Hỗ trợ 3 chế độ dựng riêng biệt + tùy chọn nhập Shotlist (.json / .md):
  1. `story`    : Kể chuyện điện ảnh (3-Act Arc, Shot Scale WS->MS->CU->ECU, Luma Continuity, J/L-Cut mềm)
  2. `drama`    : Phim ngắn / Kịch tính (Hook -> Escalation -> Climax -> Twist Hold, Tension Curve, Shot-Reverse-Shot)
  3. `talkshow` : Đa góc máy Podcast / Phỏng vấn — hỗ trợ CẢ 2 kiểu source:
                  - Kiểu 1: Các file góc máy riêng trong Bin/Folder (CAM_WIDE / CAM_HOST / CAM_GUEST + B-ROLL)
                  - Kiểu 2: Timeline đã đặt sẵn V1(Wide) / V2(Host) / V3(Guest) + A1(Host) / A2(Guest)
                  Tích hợp Active Speaker VAD/RMS, Anti-Ping-Pong Hysteresis (>= 2.5s), Anticipation J-Cut (-0.20s),
                  Safety Wide Shot (Crosstalk / Max Hold Reset), Reaction L-Cut & B-Roll Overlay trên V2.
  4. `shotlist` : Nếu người dùng chọn file `.json` hoặc `.md`, cấu trúc dựng (Phase, Duration, Scale, Camera,
                  Audio Split, Clip/Keyword) sẽ bám sát Shotlist; nếu để trống, tự động dựng theo quy tắc style.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

NARRATIVE_STYLES = ("story", "drama", "talkshow")

NARRATIVE_CLIP_COLORS = {
    "ACT1_SETUP": "Blue",
    "ACT2_JOURNEY": "Teal",
    "ACT3_RESOLUTION": "Green",
    "HOOK": "Orange",
    "ESCALATION": "Yellow",
    "CLIMAX": "Red",
    "TWIST_HOLD": "Violet",
    "INTRO_WIDE": "Blue",
    "SPEAKER_HOST": "Cyan",
    "SPEAKER_GUEST": "Teal",
    "REACTION_HOST": "Yellow",
    "REACTION_GUEST": "Yellow",
    "CROSSTALK_WIDE": "Blue",
    "WIDE_RESET": "Blue",
    "DEAD_AIR_WIDE": "Purple",
    "BROLL_OVERLAY": "Green",
    "SHOTLIST": "Cyan",
}


# =============================================================================
# 1. PARSER SHOTLIST (.JSON & .MD)
# =============================================================================

def _parse_duration_token(val: Any, default: float = 4.0) -> float:
    if isinstance(val, (int, float)) and val > 0:
        return max(0.5, float(val))
    s = str(val or "").strip().lower()
    if not s:
        return default
    # Dạng range: "0.0-4.5s" hoặc "00:05-00:10"
    m_rng = re.search(r"(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)", s)
    if m_rng:
        d = float(m_rng.group(2)) - float(m_rng.group(1))
        if d > 0.3:
            return round(d, 2)
    m_num = re.search(r"(\d+(?:\.\d+)?)", s)
    if m_num:
        return max(0.5, float(m_num.group(1)))
    return default


def _normalize_scale(val: Any) -> str:
    s = str(val or "").strip().upper()
    if "ECU" in s or "EXTREME" in s or "DAC TA" in s or "ĐẶC TẢ" in s:
        return "ECU"
    if "CU" in s or "CLOSE" in s or "CAN" in s or "CẬN" in s:
        return "CU"
    if "MS" in s or "MED" in s or "TRUNG" in s:
        return "MS"
    if "WS" in s or "WIDE" in s or "TOAN" in s or "TOÀN" in s or "2S" in s:
        return "WS"
    return ""


def _normalize_role(val: Any) -> str:
    s = str(val or "").strip().upper()
    if any(k in s for k in ("WIDE", "2SHOT", "2S", "MASTER", "CAM1", "CAM_1")):
        return "CAM_WIDE"
    if any(k in s for k in ("HOST", "MC", "INTERVIEWER", "CAM2", "CAM_2")):
        return "CAM_HOST"
    if any(k in s for k in ("GUEST", "KHACH", "KHÁCH", "CAM3", "CAM_3")):
        return "CAM_GUEST"
    if any(k in s for k in ("CHAR_A", "CHARACTER_A", "NV_A", "NHAN VAT A", "A")):
        if s in ("A", "CHAR_A", "CHARACTER_A", "NV_A", "NHAN VAT A"):
            return "CHARACTER_A"
    if any(k in s for k in ("CHAR_B", "CHARACTER_B", "NV_B", "NHAN VAT B", "B")):
        if s in ("B", "CHAR_B", "CHARACTER_B", "NV_B", "NHAN VAT B"):
            return "CHARACTER_B"
    if "BROLL" in s or "B-ROLL" in s or "B_ROLL" in s:
        return "BROLL"
    return ""


def parse_shotlist_file(shotlist_path: str) -> List[Dict[str, Any]]:
    """
    Đọc file Shotlist `.json` hoặc `.md` thành danh sách chuẩn:
      [{"phase", "duration_sec", "shot_scale", "camera_role", "audio_split", "clip_hint", "scene", "track", "note"}, ...]
    """
    p = Path(str(shotlist_path or "").strip())
    if not str(p) or not p.is_file():
        return []

    raw_text = p.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not raw_text:
        return []

    ext = p.suffix.lower()
    shots: List[Dict[str, Any]] = []

    if ext == ".json" or raw_text.startswith("{") or raw_text.startswith("["):
        data = json.loads(raw_text)
        items = data if isinstance(data, list) else (data.get("shots") or data.get("cuts") or data.get("scenes") or [])
        for idx, it in enumerate(items, 1):
            if not isinstance(it, dict):
                continue
            shots.append({
                "index": idx,
                "phase": str(it.get("phase") or it.get("act") or it.get("section") or "SHOTLIST").strip().upper(),
                "duration_sec": _parse_duration_token(it.get("duration_sec") or it.get("duration") or it.get("dur"), 4.0),
                "shot_scale": _normalize_scale(it.get("shot_scale") or it.get("scale") or it.get("framing")),
                "camera_role": _normalize_role(it.get("camera_role") or it.get("camera") or it.get("role") or it.get("speaker")),
                "audio_split": str(it.get("audio_split") or it.get("split") or "STRAIGHT").strip().upper(),
                "clip_hint": str(it.get("clip_name") or it.get("clip") or it.get("keyword") or it.get("file") or "").strip(),
                "scene": str(it.get("scene") or it.get("location") or "").strip(),
                "track": 2 if str(it.get("track") or "V1").strip().upper() in ("V2", "2") else 1,
                "note": str(it.get("note") or it.get("reason") or it.get("description") or "").strip(),
            })
        return shots

    # Markdown (.md): hỗ trợ cả Bảng Markdown (| ... |) và Danh sách gạch đầu dòng (- / 1.)
    lines = raw_text.splitlines()
    current_phase = "SHOTLIST"
    table_headers: Optional[List[str]] = None

    for line in lines:
        s = line.strip()
        if not s:
            table_headers = None
            continue
        if s.startswith("#"):
            hdr_txt = re.sub(r"^#+\s*", "", s).strip()
            if hdr_txt:
                current_phase = re.sub(r"[^A-Za-z0-9_]+", "_", hdr_txt.upper()).strip("_")[:24] or "SHOTLIST"
            table_headers = None
            continue

        # Bảng Markdown
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(re.fullmatch(r"[:\-\s]+", c or "-") for c in cells):
                continue
            if table_headers is None:
                low_cells = [c.lower() for c in cells]
                if any(k in " ".join(low_cells) for k in ("dur", "time", "scale", "shot", "phase", "clip", "cam", "scene")):
                    table_headers = low_cells
                    continue
            row: Dict[str, str] = {}
            if table_headers:
                for ci, val in enumerate(cells):
                    if ci < len(table_headers):
                        row[table_headers[ci]] = val
            else:
                for ci, val in enumerate(cells):
                    row[f"col{ci}"] = val

            def _pick(*keys: str) -> str:
                for k_want in keys:
                    for rk, rv in row.items():
                        if k_want in rk and rv:
                            return rv
                return ""

            dur_s = _parse_duration_token(_pick("dur", "time", "sec", "length", "col2"), 4.0)
            scale_s = _normalize_scale(_pick("scale", "shot", "fram", "col3"))
            role_s = _normalize_role(_pick("cam", "role", "speak", "char", "col4"))
            phase_s = _pick("phase", "act", "section", "col1") or current_phase
            split_s = (_pick("audio", "split", "cut", "col5") or "STRAIGHT").upper()
            clip_s = _pick("clip", "file", "key", "broll", "col6")
            note_s = _pick("note", "desc", "reason", "ly do", "col7")
            trk_s = _pick("trk", "track")
            shots.append({
                "index": len(shots) + 1,
                "phase": re.sub(r"[^A-Za-z0-9_]+", "_", phase_s.upper()).strip("_")[:24] or current_phase,
                "duration_sec": dur_s,
                "shot_scale": scale_s,
                "camera_role": role_s,
                "audio_split": split_s if any(k in split_s for k in ("J-CUT", "L-CUT")) else "STRAIGHT",
                "clip_hint": clip_s,
                "scene": _pick("scene", "loc"),
                "track": 2 if str(trk_s).strip().upper() in ("V2", "2") else 1,
                "note": note_s,
            })
            continue

        # Danh sách gạch đầu dòng / đánh số: "- [4.5s] [WS] [J-CUT -0.5s] Mô tả..."
        m_item = re.match(r"^(?:[-*]|\d+[.)])\s+(.+)$", s)
        if m_item:
            body = m_item.group(1)
            dur_m = re.search(r"(\d+(?:\.\d+)?)\s*s\b", body, re.IGNORECASE)
            dur_s = float(dur_m.group(1)) if dur_m else 4.0
            scale_s = _normalize_scale(body)
            role_s = _normalize_role(body)
            split_m = re.search(r"((?:J|L)-CUT(?:\s*[+-]?\d+(?:\.\d+)?s)?)", body, re.IGNORECASE)
            split_s = split_m.group(1).upper() if split_m else "STRAIGHT"
            clip_m = re.search(r"clip\s*[:=]\s*([^\s,|;\]]+)", body, re.IGNORECASE)
            shots.append({
                "index": len(shots) + 1,
                "phase": current_phase,
                "duration_sec": max(0.5, dur_s),
                "shot_scale": scale_s,
                "camera_role": role_s,
                "audio_split": split_s,
                "clip_hint": clip_m.group(1) if clip_m else "",
                "scene": "",
                "track": 2 if re.search(r"\bV2\b|\bB-?ROLL\b", body, re.IGNORECASE) else 1,
                "note": body[:80],
            })

    return shots


# =============================================================================
# 2. PHÂN LOẠI THEO TÊN BIN (A-ROLL/B-ROLL/TOÀN/TRUNG/CẬN/GIMBAL) & NGỮ NGHĨA 5 HỒI
# =============================================================================

def _fold_vi(text: str) -> str:
    """Bỏ dấu tiếng Việt & chuẩn hóa dấu phân cách về khoảng trắng để so khớp bền vững cả tên có dấu, không dấu hoặc mất dấu `_`."""
    s = str(text or "").strip().lower()
    s = s.replace("đ", "d").replace("Đ", "d")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s


def _token_space(text: str) -> str:
    """Chuyển chuỗi thành dạng token cách nhau bởi khoảng trắng ` ... ` để khớp biên từ chính xác."""
    folded = _fold_vi(text)
    cleaned = re.sub(r"[^a-z0-9]+", " ", folded).strip()
    return f" {cleaned} " if cleaned else " "


def _classify_bin_rules(bin_text: str, file_text: str) -> Dict[str, Any]:
    """
    Nhận diện ưu tiên theo **TÊN BIN** (rồi mới bổ sung từ tên file) cho quy ước tổ chức thư mục của Editor:
      - `roll_type`        : 'A_ROLL' | 'B_ROLL' | ''
      - `shot_scale`       : 'WS' (Toàn) | 'MS' (Trung) | 'CU' (Cận) | 'ECU' (Đặc tả) | ''
      - `camera_motion_tag`: 'GIMBAL_MOVING' (Gimbal/Flycam/Dolly/Handheld) | 'STATIC_TRIPOD' (Chân máy/Tĩnh) | ''
      - `bin_stage_hint`   : 1..6 nếu tên Bin ghi rõ Hồi / Mở đầu / Cao trào / Kết thúc, ngược lại 0
    """
    bt = _token_space(bin_text)
    ft = _token_space(file_text)
    both = f"{bt}{ft}"

    def _has_any(hay: str, patterns: Tuple[str, ...]) -> bool:
        return any(p in hay for p in patterns)

    # 1. A-Roll vs B-Roll (ưu tiên tên Bin tuyệt đối)
    a_roll_pats = (" a roll ", " aroll ", " a-roll ", " main ", " chinh ", " interview ", " phong van ", " thoai ", " host ", " mc ", " nhan vat ", " speaker ")
    b_roll_pats = (" b roll ", " broll ", " b-roll ", " cutaway ", " overlay ", " insert ", " minh hoa ", " canh phu ", " phu ", " stock ")
    roll_type = ""
    if _has_any(bt, b_roll_pats):
        roll_type = "B_ROLL"
    elif _has_any(bt, a_roll_pats):
        roll_type = "A_ROLL"
    elif _has_any(ft, b_roll_pats):
        roll_type = "B_ROLL"
    elif _has_any(ft, a_roll_pats):
        roll_type = "A_ROLL"

    # 2. Cỡ cảnh Toàn / Trung / Cận / Đặc tả (ưu tiên tên Bin trước tên file)
    ecu_pats = (" dac ta ", " chi tiet ", " macro ", " detail ", " ecu ", " extreme ", " san pham ", " product ", " eye ")
    cu_pats = (" can canh ", " can ", " chan dung ", " close up ", " closeup ", " portrait ", " face ", " cu ", " mat ")
    ms_pats = (" canh trung ", " trung canh ", " trung ", " medium ", " midshot ", " mid shot ", " waist ", " ms ")
    ws_pats = (" toan canh ", " canh toan ", " toan ", " boi canh ", " wide ", " establishing ", " landscape ", " flycam ", " drone ", " aerial ", " 2shot ", " 2 shot ", " master ", " ws ")

    scale = ""
    for src_t in (bt, ft):
        if _has_any(src_t, ecu_pats):
            scale = "ECU"
            break
        if _has_any(src_t, cu_pats):
            scale = "CU"
            break
        if _has_any(src_t, ms_pats):
            scale = "MS"
            break
        if _has_any(src_t, ws_pats):
            scale = "WS"
            break

    # 3. Chuyển động máy (Gimbal / Flycam / Handheld vs Tripod / Tĩnh)
    moving_pats = (" gimbal ", " handheld ", " cam tay ", " steadicam ", " dolly ", " slider ", " tracking ", " orbit ", " pan ", " tilt ", " flycam ", " drone ", " aerial ", " moving ", " dong ", " smooth camera ", " walking ")
    static_pats = (" tripod ", " chan may ", " static ", " tinh ", " locked ", " fixed ", " still ")
    motion_tag = ""
    for src_t in (bt, ft):
        if _has_any(src_t, moving_pats):
            motion_tag = "GIMBAL_MOVING"
            break
        if _has_any(src_t, static_pats):
            motion_tag = "STATIC_TRIPOD"
            break

    # 4. Gợi ý Hồi theo tên Bin (Mở đầu / Thân bài / Cao trào / Kết thúc)
    bin_stage = 0
    if _has_any(bt, (" intro ", " mo dau ", " opening ", " act 1 ", " act1 ", " hoi 1 ", " boi canh ")):
        bin_stage = 1
    elif _has_any(bt, (" setup ", " chuan bi ", " khoi dau ")):
        bin_stage = 2
    elif _has_any(bt, (" gap go ", " buoc ngoat ", " inciting ", " conflict ")):
        bin_stage = 3
    elif _has_any(bt, (" body ", " than bai ", " act 2 ", " act2 ", " hoi 2 ", " montage ", " hanh dong ")):
        bin_stage = 4
    elif _has_any(bt, (" climax ", " cao trao ", " highlight ", " dinh diem ")):
        bin_stage = 5
    elif _has_any(bt, (" outro ", " ket thuc ", " ket ", " ending ", " act 3 ", " act3 ", " hoi 3 ", " tam biet ")):
        bin_stage = 6

    return {
        "roll_type": roll_type,
        "shot_scale": scale,
        "camera_motion_tag": motion_tag,
        "bin_stage_hint": bin_stage,
        "bin_matched": bool(roll_type or scale or motion_tag or bin_stage),
    }


def _classify_semantic_story_stage(raw_name: str, bin_stage_hint: int = 0) -> Tuple[int, str]:
    """
    Phân loại giai đoạn câu chuyện 5 Hồi (Stage 1..6) từ ngữ nghĩa tên file Việt (kể cả bị mất dấu `_`) & Anh:
      1 = Bối cảnh mở màn (Establishing)
      2 = Giới thiệu nhân vật & chuẩn bị / gieo tình huống (Setup / Prep)
      3 = Bước ngoặt gặp gỡ / bất ngờ (Inciting / Meeting)
      4 = Gắn kết / trò chuyện / đi dạo / vui chơi (Montage)
      5 = Cao trào cảm xúc / tặng quà / ngắm cây thông (Climax / Payoff)
      6 = Chào tạm biệt / kết thúc (Outro / Farewell)
      0 = Không có từ khóa ngữ nghĩa rõ ràng (dùng thuật toán chuẩn)
    """
    if bin_stage_hint > 0:
        labels = {1: "BIN_ACT1", 2: "BIN_PREP", 3: "BIN_INCITING", 4: "BIN_MONTAGE", 5: "BIN_CLIMAX", 6: "BIN_OUTRO"}
        return bin_stage_hint, labels.get(bin_stage_hint, "BIN_STAGE")

    low = _fold_vi(raw_name)
    tok = _token_space(raw_name)

    # Stage 6 (Ưu tiên kiểm tra trước để không bao giờ xếp 'chào tạm biệt' vào giữa phim!)
    if any(k in low for k in ("ch_o_t_m_bi_t", "chao_tam_biet", "tam_biet", "goodbye", "farewell", "walking_away", "wave_bye")) or \
       any(k in tok for k in (" goodbye ", " farewell ", " outro ", " ending ", " tam biet ", " ket thuc ")):
        return 6, "SEM_OUTRO"

    # Stage 5 (Cao trào / Tặng quà / Đeo vòng / Ngắm cây thông)
    if any(k in low for k in ("gives_", "giving_", "receiving_gift", "necklace", "ng_m_c_y_th_ng", "ngam_cay_thong", "proposal", "climax")) or \
       any(k in tok for k in (" gives ", " receiving gifts ", " necklace ", " kiss ", " hug ", " climax ", " reveal ", " tang qua ")):
        return 5, "SEM_CLIMAX"

    # Stage 3 (Bước ngoặt gặp gỡ / nhìn thấy / bất ngờ)
    if any(k in low for k in ("nh_n_th_y", "nhan_thay", "surprised", "meeting_", "old_friend", "reunion", "turn_around", "recognize")) or \
       any(k in tok for k in (" surprised ", " meeting ", " reunion ", " spotted ", " bat ngo ", " gap lai ")):
        return 3, "SEM_INCITING"

    # Stage 2 (Giới thiệu nhân vật đơn / chọn quà / cầm quà bước đi / bước đến)
    if any(k in low for k in ("ch_n_chi_c_v_ng", "chon_chiec_vong", "holding_gift", "b__c___n", "buoc_den", "ng_i_ng_m", "ngoi_ngam", "nh_n_khung", "nhin_khung")) or \
       any(k in tok for k in (" holding gift ", " choosing ", " picking ", " waiting ", " preparing ", " alone ", " walking ")):
        return 2, "SEM_SETUP_PREP"

    # Stage 4 (Montage 2 người: trò chuyện, đi dạo, mua sắm, vui chơi, chạy, cười)
    if any(k in low for k in ("talking_happily", "shopping", "laughing", "i_d_o", "di_dao", "ch_i_vui", "ch_y_vui", "b_n_b__c__i", "vui_v_")) or \
       any(k in tok for k in (" talking ", " shopping ", " laughing ", " happily ", " playing ", " running ", " strolling ", " together ", " friends ", " vui ve ")):
        return 4, "SEM_MONTAGE"

    # Stage 1 (Bối cảnh rộng / chuyển động máy mở không gian)
    if any(k in low for k in ("khung_c_nh_xung_quanh", "khung_canh", "xung_quanh", "smooth_camera", "zoom_in_slow")) or \
       any(k in tok for k in (" landscape ", " scenery ", " establishing ", " aerial ", " drone ", " flycam ", " opening ", " intro ")):
        return 1, "SEM_ESTABLISHING"

    return 0, ""


def classify_clip_shot_metadata(clip: Dict[str, Any], index: int = 0) -> Dict[str, Any]:
    """
    Gán nhãn thông minh kết hợp **Quy tắc Tên Bin** (`A-roll`, `B-roll`, `Toàn`, `Trung`, `Cận`, `Đặc tả`, `Gimbal`, `Chân máy`...)
    và **Ngữ nghĩa 5 Hồi** (`semantic_stage 1..6`) cho từng clip trong catalog.
    """
    name = str(clip.get("name") or clip.get("clip_name") or "")
    fp = str(clip.get("file_path") or "")
    parent_dir = Path(fp).parent.name if fp else ""
    sub_bin = str(
        clip.get("relative_folder")
        or clip.get("bin_name")
        or clip.get("sub_bin")
        or clip.get("bin")
        or parent_dir
        or "Scene_01"
    )
    bin_info = _classify_bin_rules(sub_bin, name)
    combined_tok = _token_space(f"{sub_bin} {name}")

    # 1. Shot scale (ưu tiên kết quả nhận diện theo Tên Bin / Tên file Việt-Anh)
    scale = bin_info["shot_scale"]
    if not scale:
        scale = ("WS", "MS", "CU", "MS", "CU", "ECU")[index % 6]

    # 2. Camera role (hỗ trợ cả A-Roll / B-Roll từ tên Bin và Talkshow/Drama roles)
    if any(k in combined_tok for k in (" cam wide ", " wide cam ", " 2shot ", " 2 shot ", " master ", " cam1 ", " cam 1 ", " goc rong ")):
        role = "CAM_WIDE"
    elif any(k in combined_tok for k in (" cam host ", " host ", " mc ", " interviewer ", " cam2 ", " cam 2 ")):
        role = "CAM_HOST"
    elif any(k in combined_tok for k in (" cam guest ", " guest ", " khach ", " interviewee ", " cam3 ", " cam 3 ")):
        role = "CAM_GUEST"
    elif bin_info["roll_type"] == "B_ROLL":
        role = "BROLL"
    elif bin_info["roll_type"] == "A_ROLL":
        role = "A_ROLL"
    elif any(k in combined_tok for k in (" char a ", " character a ", " nv a ", " person a ")):
        role = "CHARACTER_A"
    elif any(k in combined_tok for k in (" char b ", " character b ", " nv b ", " person b ")):
        role = "CHARACTER_B"
    else:
        role = ("BROLL", "CHARACTER_A", "CHARACTER_B")[index % 3]

    # 3. Ngữ nghĩa 5 Hồi (Semantic Story Stage)
    sem_stage, sem_tag = _classify_semantic_story_stage(name, bin_stage_hint=bin_info["bin_stage_hint"])

    # 4. Emotion / Drama intensity score (0..1)
    scale_emo = {"WS": 0.35, "MS": 0.55, "CU": 0.80, "ECU": 0.94}.get(scale, 0.50)
    contrast = float(clip.get("luma_contrast") or 0.18)
    emo = min(0.99, max(0.15, scale_emo + (contrast - 0.18) * 0.6))

    meta = dict(clip)
    meta["shot_scale"] = scale
    meta["shot_scale_explicit"] = bool(bin_info["shot_scale"])
    meta["camera_role"] = role
    meta["roll_type"] = bin_info["roll_type"]  # 'A_ROLL' | 'B_ROLL' | ''
    meta["camera_motion_tag"] = bin_info["camera_motion_tag"]  # 'GIMBAL_MOVING' | 'STATIC_TRIPOD' | ''
    meta["semantic_stage"] = sem_stage
    meta["semantic_tag"] = sem_tag
    meta["scene_group"] = sub_bin
    meta["emotion_score"] = round(emo, 3)
    meta["luma_mean"] = float(clip.get("luma_mean") or 0.45)
    return meta


# =============================================================================
# 3. PHÂN TÍCH ÂM THANH ACTIVE SPEAKER CHO TALK SHOW (VAD + RMS)
# =============================================================================

def _extract_rms_envelope(audio_path: str, total_duration: float, step_sec: float = 0.25) -> Optional[np.ndarray]:
    """Đọc sóng âm thanh (PyAV) và tính chuỗi RMS theo cửa sổ `step_sec` giây."""
    if not audio_path or not os.path.isfile(audio_path):
        return None
    n_bins = max(4, int(math.ceil(total_duration / step_sec)))
    try:
        import av
        container = av.open(audio_path)
        a_streams = [s for s in container.streams if s.type == "audio"]
        if not a_streams:
            container.close()
            return None
        stream = a_streams[0]
        sr = int(stream.rate or 48000)
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=16000)
        sr = 16000
        samples_per_bin = max(1, int(sr * step_sec))
        sums = np.zeros(n_bins, dtype=np.float64)
        counts = np.zeros(n_bins, dtype=np.int64)
        cur_sample = 0
        max_samples = n_bins * samples_per_bin

        for frame in container.decode(stream):
            if cur_sample >= max_samples:
                break
            for rf in resampler.resample(frame):
                arr = rf.to_ndarray().reshape(-1).astype(np.float64)
                if len(arr) == 0:
                    continue
                end_s = min(max_samples, cur_sample + len(arr))
                arr = arr[: end_s - cur_sample]
                idx0 = cur_sample // samples_per_bin
                idx1 = (end_s - 1) // samples_per_bin
                for bi in range(idx0, min(n_bins, idx1 + 1)):
                    lo = max(0, bi * samples_per_bin - cur_sample)
                    hi = min(len(arr), (bi + 1) * samples_per_bin - cur_sample)
                    if hi > lo:
                        seg = arr[lo:hi]
                        sums[bi] += float(np.sum(seg * seg))
                        counts[bi] += (hi - lo)
                cur_sample = end_s
        container.close()
        rms = np.sqrt(sums / np.maximum(1, counts))
        return rms
    except Exception:
        return None


def analyze_talkshow_audio_segments(
    audio_items: List[Dict[str, Any]],
    total_duration: float,
    timeline_tracks: Optional[Dict[str, Any]] = None,
    seed: int = 42,
) -> List[Dict[str, Any]]:
    """
    Phân tích đoạn nói của HOST / GUEST / CROSSTALK / SILENCE từ:
      - Track A1 (HOST) & Track A2 (GUEST) của Timeline Multicam (Kiểu 2)
      - Hoặc 2 file audio rời / 2 file video góc máy Host & Guest (Kiểu 1)
      - Fallback có cấu trúc tự nhiên nếu chỉ có 1 track audio gộp.
    """
    step_sec = 0.25
    host_audio = ""
    guest_audio = ""

    # Ưu tiên track A1/A2 từ Timeline Multicam (Kiểu 2)
    if isinstance(timeline_tracks, dict):
        a_tracks = timeline_tracks.get("audio") or {}
        if a_tracks.get("1"):
            host_audio = str(a_tracks["1"][0].get("file_path") or "")
        if a_tracks.get("2"):
            guest_audio = str(a_tracks["2"][0].get("file_path") or "")

    # Nếu chưa có đủ 2 track rời, lấy từ danh sách audio_items
    if not host_audio and len(audio_items) >= 1:
        host_audio = str(audio_items[0].get("file_path") or "")
    if not guest_audio and len(audio_items) >= 2:
        guest_audio = str(audio_items[1].get("file_path") or "")

    rms_h = _extract_rms_envelope(host_audio, total_duration, step_sec) if host_audio else None
    rms_g = _extract_rms_envelope(guest_audio, total_duration, step_sec) if (guest_audio and guest_audio != host_audio) else None

    if rms_h is not None and rms_g is not None:
        n = min(len(rms_h), len(rms_g))
        rms_h, rms_g = rms_h[:n], rms_g[:n]
        thr_h = max(0.012, float(np.percentile(rms_h, 35)) * 1.8)
        thr_g = max(0.012, float(np.percentile(rms_g, 35)) * 1.8)
        raw_labels: List[str] = []
        for i in range(n):
            ah = rms_h[i] > thr_h
            ag = rms_g[i] > thr_g
            if ah and ag:
                raw_labels.append("CROSSTALK")
            elif ah:
                raw_labels.append("HOST")
            elif ag:
                raw_labels.append("GUEST")
            else:
                raw_labels.append("SILENCE")

        segs: List[Dict[str, Any]] = []
        i = 0
        while i < n:
            j = i + 1
            while j < n and raw_labels[j] == raw_labels[i]:
                j += 1
            segs.append({
                "t_start": round(i * step_sec, 2),
                "t_end": round(min(total_duration, j * step_sec), 2),
                "active_speaker": raw_labels[i],
                "listener_reaction": 0.78 if (j - i) * step_sec > 8.0 else 0.40,
            })
            i = j
        if segs:
            return segs

    # Fallback: 1 track audio gộp hoặc chế độ giả lập -> tạo phân đoạn đối thoại tự nhiên bám năng lượng track 1
    rng = random.Random(seed)
    segs = []
    t = 0.0
    turn = 0
    while t < total_duration - 1.0:
        rem = total_duration - t
        if turn == 0:
            dur = min(rem, rng.uniform(3.5, 5.5))
            spk = "HOST"
        elif turn % 4 == 3 and rem > 4.0:
            dur = min(rem, rng.uniform(2.8, 4.0))
            spk = "CROSSTALK"
        else:
            dur = min(rem, rng.uniform(6.0, 15.5))
            spk = "GUEST" if (turn % 2 == 1) else "HOST"
        segs.append({
            "t_start": round(t, 2),
            "t_end": round(min(total_duration, t + dur), 2),
            "active_speaker": spk,
            "listener_reaction": round(rng.uniform(0.55, 0.90), 2),
        })
        t += dur
        turn += 1
    return segs


# =============================================================================
# 4. BỘ DỰNG CUT-LIST CHUẨN CHO STORY / DRAMA / TALK SHOW / SHOTLIST
# =============================================================================

def _make_cut_record(
    idx: int,
    clip: Dict[str, Any],
    t_start: float,
    t_end: float,
    fps: float,
    phase: str,
    audio_split: str,
    reason: str,
    track_index: int = 1,
    sync_source_to_timeline: bool = False,
) -> Dict[str, Any]:
    rec_in = int(round(t_start * fps))
    rec_out = max(rec_in + 1, int(round(t_end * fps)))
    dur_f = rec_out - rec_in
    dur_s = round(dur_f / fps, 4)

    src_dur = float(clip.get("duration_sec") or 12.0)
    src_fps = float(clip.get("fps") or fps)
    if sync_source_to_timeline:
        # Talk Show Multicam: giữ khớp tuyệt đối thời gian source theo timeline (lip-sync 100%)
        src_in = max(0.0, min(max(0.0, src_dur - dur_s), t_start))
    else:
        # Story / Drama: bỏ nhẹ đầu clip (handle 1.0s) để tránh rung máy đầu shot
        max_in = max(0.0, src_dur - dur_s - 0.3)
        src_in = min(max_in, max(0.0, min(1.0, src_dur * 0.10)))

    src_in_f = int(round(src_in * src_fps))
    color = NARRATIVE_CLIP_COLORS.get(phase, "Cyan")

    return {
        "index": idx,
        "track_index": track_index,
        "section": phase.lower(),
        "phase": phase,
        "record_in_frame": rec_in,
        "record_out_frame": rec_out,
        "duration_frames": dur_f,
        "record_in_sec": round(rec_in / fps, 4),
        "record_out_sec": round(rec_out / fps, 4),
        "duration_sec": dur_s,
        "beats": round(dur_s * 2.0, 1),
        "clip_name": clip.get("name", f"clip_{idx}"),
        "file_path": clip.get("file_path", ""),
        "media_id": clip.get("media_id", ""),
        "source_fps": src_fps,
        "source_total_frames": int(clip.get("frames") or round(src_dur * src_fps)),
        "source_in_sec": round(src_in, 4),
        "source_start_frame": src_in_f,
        "shot_scale": clip.get("shot_scale", "MS"),
        "camera_role": clip.get("camera_role", "BROLL"),
        "audio_split": audio_split,
        "clip_color": color,
        "transition": None,
        "reason": reason,
        "luma_mean": float(clip.get("luma_mean") or 0.45),
        "luma_contrast": float(clip.get("luma_contrast") or 0.18),
    }


def _plan_from_shotlist(
    shotlist: List[Dict[str, Any]],
    enriched_pool: List[Dict[str, Any]],
    fps: float,
    seed: int,
    sync_multicam: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Dựng Cut-List bám sát file Shotlist (.json / .md) mà người dùng đã import."""
    rng = random.Random(seed)
    v1_cuts: List[Dict[str, Any]] = []
    v2_cuts: List[Dict[str, Any]] = []
    used_ids = set()
    t = 0.0
    prev_clip: Optional[Dict[str, Any]] = None

    for sh in shotlist:
        dur = max(0.5, float(sh.get("duration_sec") or 4.0))
        want_scale = sh.get("shot_scale") or ""
        want_role = sh.get("camera_role") or ""
        hint = (sh.get("clip_hint") or "").lower()
        want_scene = (sh.get("scene") or "").lower()
        trk = int(sh.get("track") or 1)

        def _score(c: Dict[str, Any]) -> float:
            s = 0.0
            cname = str(c.get("name") or "").lower()
            cbin = str(c.get("scene_group") or "").lower()
            if hint and (hint in cname or hint in cbin):
                s += 12.0
            if want_scene and (want_scene in cname or want_scene in cbin):
                s += 4.5
            if want_role and c.get("camera_role") == want_role:
                s += 5.0
            if want_scale and c.get("shot_scale") == want_scale:
                s += 3.5
            if c.get("name") not in used_ids:
                s += 1.5
            if prev_clip and c.get("name") == prev_clip.get("name") and not sync_multicam:
                s -= 8.0
            return s + rng.uniform(0.0, 0.2)

        chosen = max(enriched_pool, key=_score)
        used_ids.add(chosen.get("name"))
        reason = sh.get("note") or f"Shotlist #{sh['index']} ({sh['phase']} | {want_scale or chosen['shot_scale']})"

        if trk == 2:
            b_start = max(0.0, t - dur) if t >= dur else 0.0
            rec = _make_cut_record(
                len(v2_cuts) + 1, chosen, b_start, b_start + dur, fps,
                sh["phase"], "MUTE_V2", reason, track_index=2, sync_source_to_timeline=False,
            )
            v2_cuts.append(rec)
        else:
            rec = _make_cut_record(
                len(v1_cuts) + 1, chosen, t, t + dur, fps,
                sh["phase"], sh.get("audio_split") or "STRAIGHT", reason,
                track_index=1, sync_source_to_timeline=sync_multicam,
            )
            v1_cuts.append(rec)
            prev_clip = chosen
            t = round(t + dur, 4)

    metrics = {
        "mode": "shotlist_guided",
        "total_v1_cuts": len(v1_cuts),
        "total_v2_brolls": len(v2_cuts),
        "total_duration_sec": round(t, 2),
    }
    return v1_cuts, v2_cuts, metrics



NARRATIVE_STRUCTURES: Dict[str, Dict[str, Any]] = {
    "ST-01": {"mode": "story", "name": "Hành trình 5 Hồi cổ điển (Classic 5-Act)", "transition": "SMOOTH"},
    "ST-02": {"mode": "story", "name": "Biến đổi Trước – Sau (Before -> Process -> After)", "transition": "SMOOTH"},
    "ST-03": {"mode": "story", "name": "Nhật ký thời gian (Day-in-the-Life)", "transition": "SMOOTH"},
    "ST-04": {"mode": "story", "name": "Kể chuyện có thoại / VO (A-Roll Driven)", "transition": "J_L_CUT"},
    "ST-05": {"mode": "story", "name": "Chân dung cảm xúc / Không gian (Atmospheric)", "transition": "CROSS_DISSOLVE"},
    "DR-01": {"mode": "drama", "name": "Mở ngược từ Cao trào (In Medias Res)", "transition": "HARD_CUT"},
    "DR-02": {"mode": "drama", "name": "Đối đầu hai tuyến (Shot-Reverse-Shot)", "transition": "HARD_CUT"},
    "DR-03": {"mode": "drama", "name": "Nút thắt & Đảo chiều (Setup -> False Calm -> Twist)", "transition": "HARD_CUT"},
    "DR-04": {"mode": "drama", "name": "Đếm ngược / Áp lực (High-Tension Pacing)", "transition": "HARD_CUT"},
    "DR-05": {"mode": "drama", "name": "Tự sự kịch tính (Emotional Climax)", "transition": "J_L_CUT"},
}


def detect_narrative_structure(
    mode: str,
    enriched_pool: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Phân loại tự động 1 trong 10 cấu trúc video ngắn (ST-01..05 cho STORY, DR-01..05 cho DRAMA)
    dựa trên tên Bin/File, tỷ lệ A-Roll/B-Roll, số tuyến nhân vật, motion, cỡ cảnh và số bối cảnh.
    """
    m = str(mode or "story").strip().lower()
    is_drama = (m == "drama")
    n = len(enriched_pool)
    if n < 4:
        code = "DR-01" if is_drama else "ST-01"
        info = dict(NARRATIVE_STRUCTURES[code])
        info.update({"code": code, "reason": f"Ít clip ({n} < 4), dùng cấu trúc mặc định an toàn"})
        return info

    all_tokens = " ".join(
        _token_space(f"{c.get('bin_name', '')} {c.get('name', '')}") for c in enriched_pool
    )
    has_before_after = any(k in all_tokens for k in (
        " truoc ", " sau ", " before ", " after ", " qua trinh ", " process ", " thanh qua ", " makeover ", " reveal "
    ))
    has_twist_kw = any(k in all_tokens for k in (
        " twist ", " cao trao ", " climax ", " xung dot ", " bat ngo ", " lat keo ", " conflict "
    ))
    has_dual_cam_kw = any(k in all_tokens for k in (
        " cam a ", " cam b ", " goc 1 ", " goc 2 ", " doi thoai ", " tranh luan ", " nhan vat 1 ", " nhan vat 2 "
    ))

    roles = {str(c.get("camera_role") or "") for c in enriched_pool}
    has_two_chars = ("CHARACTER_A" in roles and "CHARACTER_B" in roles) or has_dual_cam_kw

    aroll_cnt = sum(1 for c in enriched_pool if c.get("roll_type") == "A_ROLL")
    broll_cnt = sum(1 for c in enriched_pool if c.get("roll_type") == "B_ROLL")
    has_ab_roll = (aroll_cnt > 0 and broll_cnt > 0) or (aroll_cnt / max(1, n) >= 0.40)

    motions = [float(c.get("motion_score", 0.45)) for c in enriched_pool]
    mean_motion = float(np.mean(motions)) if motions else 0.45
    med_motion = float(np.median(motions)) if motions else 0.45
    max_motion = float(np.max(motions)) if motions else 0.45

    cu_cnt = sum(1 for c in enriched_pool if c.get("shot_scale") in ("CU", "ECU"))
    cu_ratio = cu_cnt / max(1, n)
    scenes = {str(c.get("scene_group") or "Scene_01") for c in enriched_pool}
    sem_tagged_cnt = sum(1 for c in enriched_pool if int(c.get("semantic_stage") or 0) > 0)
    use_semantic_arc = (sem_tagged_cnt / max(1, n)) >= 0.25

    if not is_drama:
        if has_before_after:
            code, reason = "ST-02", "Phát hiện nhóm Trước/Sau hoặc Quá trình/Thành quả"
        elif has_ab_roll:
            code, reason = "ST-04", f"Phát hiện cấu trúc A-Roll ({aroll_cnt}) + B-Roll ({broll_cnt})"
        elif mean_motion <= 0.36 and cu_ratio >= 0.40:
            code, reason = "ST-05", f"Nhịp tĩnh cảm xúc (motion={mean_motion:.2f}, cận={cu_ratio*100:.0f}%)"
        elif len(scenes) >= 3 and not use_semantic_arc:
            code, reason = "ST-03", f"Nhiều bối cảnh nối tiếp ({len(scenes)} cụm) -> giữ mạch thời gian"
        else:
            code, reason = "ST-01", "Hành trình 5 hồi chuẩn (tận dụng cỡ cảnh & ngữ nghĩa)"
    else:
        if has_twist_kw or has_before_after:
            code, reason = "DR-03", "Phát hiện tín hiệu Twist / Nút thắt đảo chiều"
        elif has_two_chars:
            code, reason = "DR-02", "Phát hiện 2 tuyến góc máy / nhân vật -> cắt luân phiên tăng tốc"
        elif mean_motion >= 0.62:
            code, reason = "DR-04", f"Năng lượng chuyển động cao liên tục (motion={mean_motion:.2f})"
        elif (has_ab_roll or cu_ratio >= 0.50) and mean_motion <= 0.42:
            code, reason = "DR-05", f"Tự sự cận cảm xúc (cận={cu_ratio*100:.0f}%, motion={mean_motion:.2f})"
        elif max_motion >= max(0.75, med_motion * 1.65):
            code, reason = "DR-01", f"Có đỉnh cao trào nổi bật (max_motion={max_motion:.2f}) -> Mở ngược"
        else:
            code, reason = "DR-01", "Cấu trúc Drama mặc định (Mở ngược -> Leo thang -> Cao trào)"

    info = dict(NARRATIVE_STRUCTURES[code])
    info.update({"code": code, "reason": reason})
    return info


def _plan_story_auto(
    enriched_pool: List[Dict[str, Any]],
    total_duration: float,
    fps: float,
    seed: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    STORY tự động nâng cao:
      - Tận dụng **Quy tắc Tên Bin** (`A-Roll` / `B-Roll` / `Toàn` / `Trung` / `Cận` / `Đặc tả` / `Gimbal` / `Chân máy`).
      - Tích hợp **Semantic 5-Act Narrative Arc** khi >= 25% clip có ngữ nghĩa hành động hoặc tên Bin theo hồi,
        đảm bảo đúng nhân quả (Bối cảnh -> Chuẩn bị -> Gặp gỡ -> Gắn kết/Vui vẻ -> Cao trào/Tặng quà -> Tạm biệt).
      - Fallback mượt về 3-Act Arc + Shot Scale Progression + Luma Continuity nếu clip chỉ đánh số máy (`C0001.mp4`).
    """
    rng = random.Random(seed)
    scenes = sorted({str(c.get("scene_group") or "Scene_01") for c in enriched_pool})
    sem_tagged_cnt = sum(1 for c in enriched_pool if int(c.get("semantic_stage") or 0) > 0)
    use_semantic_arc = (len(enriched_pool) >= 4) and (sem_tagged_cnt / max(1, len(enriched_pool)) >= 0.25)

    struct_info = detect_narrative_structure("story", enriched_pool)
    struct_code = struct_info["code"]
    has_aroll = any(c.get("roll_type") == "A_ROLL" for c in enriched_pool)
    has_broll = any(c.get("roll_type") == "B_ROLL" for c in enriched_pool)
    use_ab_roll = (has_aroll and has_broll) or (struct_code == "ST-04" and has_aroll)

    cuts: List[Dict[str, Any]] = []
    used = set()
    prev: Optional[Dict[str, Any]] = None
    t = 0.0
    idx = 1
    jump_cuts = 0
    split_edits = 0
    scale_cycle = ["WS", "MS", "CU", "MS", "CU", "ECU"]
    cpos = 0

    while t < total_duration - 1.2:
        prog = t / max(1.0, total_duration)
        if struct_code == "ST-02":
            want_stage = 0
            if prog < 0.25:
                phase, target_dur, desired_scale, want_motion = "ACT1_BEFORE", rng.uniform(2.3, 3.2), "WS", "STATIC_TRIPOD"
                target_scene = scenes[0]
            elif prog < 0.72:
                phase, target_dur = "ACT2_PROCESS", rng.uniform(1.3, 2.0)
                desired_scale = "CU" if (idx % 2 == 0) else "ECU"
                want_motion = "GIMBAL_MOVING"
                target_scene = scenes[min(len(scenes) - 1, 1)]
            else:
                phase, target_dur, desired_scale, want_motion = "ACT3_AFTER_REVEAL", rng.uniform(3.2, 4.4), "WS" if (total_duration - t) <= 5.0 else "MS", "STATIC_TRIPOD"
                target_scene = scenes[-1]
        elif struct_code == "ST-05":
            want_stage = 0
            target_dur = rng.uniform(3.4, 4.8)
            phase = "ACT1_MOOD_OPEN" if prog < 0.22 else ("ACT2_MOOD_FLOW" if prog < 0.78 else "ACT3_MOOD_CLOSE")
            desired_scale = "ECU" if idx == 1 else ("CU" if prog < 0.75 else "WS")
            want_motion = "STATIC_TRIPOD"
            target_scene = scenes[min(len(scenes) - 1, int(prog * len(scenes)))]
        elif struct_code == "ST-03":
            want_stage = 0
            sc_idx = min(len(scenes) - 1, int(prog * len(scenes)))
            target_scene = scenes[sc_idx]
            phase = "ACT1_DAY_START" if prog < 0.25 else ("ACT2_DAY_LOG" if prog < 0.78 else "ACT3_DAY_END")
            target_dur = rng.uniform(2.6, 3.8)
            desired_scale = ("WS", "MS", "CU")[(idx - 1) % 3]
            want_motion = "GIMBAL_MOVING" if (idx % 3 != 1) else "STATIC_TRIPOD"
        elif use_semantic_arc:
            if prog < 0.14:
                phase, want_stage, target_dur = "ACT1_SETUP", 1, rng.uniform(3.8, 4.6)
                desired_scale, want_motion = "WS", "STATIC_TRIPOD"
            elif prog < 0.36:
                phase, want_stage, target_dur = "ACT1_SETUP", 2, rng.uniform(4.6, 5.4)
                desired_scale, want_motion = "MS", ""
            elif prog < 0.49:
                phase, want_stage, target_dur = "ACT2_JOURNEY", 3, rng.uniform(4.0, 4.8)
                desired_scale, want_motion = "CU", ""
            elif prog < 0.80:
                phase, want_stage, target_dur = "ACT2_JOURNEY", 4, rng.uniform(4.4, 5.2)
                desired_scale = scale_cycle[cpos % len(scale_cycle)]
                want_motion = "GIMBAL_MOVING"
                cpos += 1
            elif prog < 0.93:
                phase, want_stage, target_dur = "ACT3_RESOLUTION", 5, rng.uniform(5.2, 6.2)
                desired_scale, want_motion = "CU", ""
            else:
                phase, want_stage, target_dur = "ACT3_RESOLUTION", 6, rng.uniform(5.2, 6.5)
                desired_scale, want_motion = "WS", "STATIC_TRIPOD"
            target_scene = scenes[0]
        else:
            want_stage = 0
            if prog < 0.20:
                phase = "ACT1_SETUP"
                target_dur = rng.uniform(4.8, 6.2)
                target_scene = scenes[0]
                desired_scale = "WS" if idx == 1 else ("MS" if idx == 2 else "CU")
                want_motion = "STATIC_TRIPOD"
            elif prog < 0.75:
                phase = "ACT2_JOURNEY"
                target_dur = rng.uniform(3.2, 4.8)
                sc_i = min(len(scenes) - 1, 1 if prog < 0.50 else len(scenes) - 1)
                target_scene = scenes[sc_i]
                desired_scale = scale_cycle[cpos % len(scale_cycle)]
                want_motion = "GIMBAL_MOVING"
                cpos += 1
            else:
                phase = "ACT3_RESOLUTION"
                target_dur = rng.uniform(4.8, 6.8)
                target_scene = scenes[-1]
                desired_scale = "WS" if (total_duration - t) <= 7.5 else ("CU" if prev and prev["shot_scale"] != "CU" else "MS")
                want_motion = "STATIC_TRIPOD"

        rem = total_duration - t
        dur = rem if rem <= target_dur + 1.8 else round(target_dur, 2)
        # Nếu dùng A-Roll + B-Roll: xen kẽ A-Roll làm xương sống (nhịp lẻ / đầu / cuối) & B-Roll minh họa (nhịp chẵn giữa)
        want_roll = ""
        if use_ab_roll:
            want_roll = "A_ROLL" if (idx == 1 or rem <= 8.0 or (idx % 3 != 0)) else "B_ROLL"

        def _score(c: Dict[str, Any]) -> float:
            s = 0.0
            if use_semantic_arc:
                st_c = int(c.get("semantic_stage") or 0)
                if st_c == want_stage:
                    s += 12.0
                elif st_c > 0 and abs(st_c - want_stage) == 1:
                    s += 3.5
                elif st_c > 0:
                    s -= 5.0 * abs(st_c - want_stage)
                # Khóa nhân quả cứng: không bao giờ đưa 'Tạm biệt/Kết thúc' lên trước 82% hoặc 'Tặng quà' trước 55%
                if st_c == 6 and prog < 0.82:
                    s -= 24.0
                if st_c == 5 and prog < 0.55:
                    s -= 14.0
                if st_c == 1 and prog > 0.40:
                    s -= 9.0
            else:
                if c["scene_group"] == target_scene:
                    s += 4.0

            if c["shot_scale"] == desired_scale:
                s += 4.5 if c.get("shot_scale_explicit") else 3.5
            if want_roll and c.get("roll_type") == want_roll:
                s += 6.0
            if want_motion and c.get("camera_motion_tag") == want_motion:
                s += 3.0
            if c["name"] not in used:
                s += 6.5 if use_semantic_arc else 2.5
            else:
                s -= 4.0
            if prev is not None:
                if c["name"] == prev["name"]:
                    s -= 18.0
                if not use_semantic_arc:
                    if c["shot_scale"] == prev["shot_scale"] and c["camera_role"] == prev["camera_role"]:
                        s -= 10.0
                    elif c["shot_scale"] == prev["shot_scale"]:
                        s -= 3.0
                s -= abs(c["luma_mean"] - prev["luma_mean"]) * 4.0
            return s + rng.uniform(0.0, 0.25)

        chosen = max(enriched_pool, key=_score)
        used.add(chosen["name"])
        if prev and chosen["shot_scale"] == prev["shot_scale"] and chosen["camera_role"] == prev["camera_role"]:
            jump_cuts += 1

        tag_extra = []
        if chosen.get("roll_type"):
            tag_extra.append(chosen["roll_type"])
        if chosen.get("camera_motion_tag"):
            tag_extra.append("GIMBAL" if chosen["camera_motion_tag"] == "GIMBAL_MOVING" else "TRIPOD")
        if chosen.get("semantic_tag"):
            tag_extra.append(chosen["semantic_tag"])
        extra_str = f" [{' | '.join(tag_extra)}]" if tag_extra else ""

        if prev is None:
            split, reason = "STRAIGHT", f"STORY Act 1 — Mở câu chuyện ({chosen['shot_scale']}){extra_str}"
        elif chosen["scene_group"] != prev["scene_group"]:
            split, reason = "J-CUT -0.60s", f"STORY chuyển Bin -> {chosen['scene_group']} (J-Cut){extra_str}"
            split_edits += 1
        elif prev["shot_scale"] in ("CU", "ECU") and chosen["shot_scale"] == "WS":
            split, reason = "L-CUT +0.50s", f"STORY mở rộng không gian (L-Cut){extra_str}"
            split_edits += 1
        else:
            split, reason = "STRAIGHT", f"STORY {phase}: {prev['shot_scale']} -> {chosen['shot_scale']}{extra_str}"

        cuts.append(_make_cut_record(idx, chosen, t, t + dur, fps, phase, split, reason))
        prev = chosen
        t = round(t + dur, 4)
        idx += 1

    return cuts, {
        "mode": "story_semantic_5act" if use_semantic_arc else "story_auto",
        "narrative_structure": struct_info,
        "semantic_arc_enabled": use_semantic_arc,
        "ab_roll_enabled": use_ab_roll,
        "total_v1_cuts": len(cuts),
        "avg_shot_sec": round(total_duration / max(1, len(cuts)), 2),
        "jump_cuts": jump_cuts,
        "split_edits": split_edits,
    }


def _plan_drama_auto(
    enriched_pool: List[Dict[str, Any]],
    total_duration: float,
    fps: float,
    seed: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """DRAMA tự động: Hook -> Escalation -> Climax -> Twist Hold + Tension Curve + Shot-Reverse-Shot."""
    rng = random.Random(seed)
    struct_info = detect_narrative_structure("drama", enriched_pool)
    struct_code = struct_info["code"]
    peak_clip = max(enriched_pool, key=lambda c: float(c.get("motion_score", 0.45)) * 0.6 + float(c.get("emotion_score", 0.5)) * 0.4)
    cuts: List[Dict[str, Any]] = []
    used = set()
    prev: Optional[Dict[str, Any]] = None
    t = 0.0
    idx = 1
    jump_cuts = 0
    srs_pairs = 0
    split_edits = 0

    while t < total_duration - 0.8:
        prog = t / max(1.0, total_duration)
        if struct_code == "DR-01" and idx == 1:
            phase, tension = "COLD_OPEN_PEAK", 0.96
            target_dur = rng.uniform(1.15, 1.60)
            desired_scales = ("CU", "ECU")
        elif struct_code == "DR-02":
            if prog < 0.18:
                phase, tension, target_dur, desired_scales = "SETUP_DUAL", 0.45, rng.uniform(2.2, 2.7), ("MS", "WS")
            elif prog < 0.82:
                phase = "SRS_ESCALATION"
                tension = 0.45 + 0.50 * ((prog - 0.18) / 0.64)
                target_dur = max(0.70, 2.55 * (0.35 ** ((prog - 0.18) / 0.64)))
                desired_scales = ("CU", "ECU") if tension > 0.65 else ("MS", "CU")
            else:
                phase, tension, target_dur, desired_scales = "CLIMAX_REACTION", 0.95, rng.uniform(1.4, 2.4), ("ECU", "CU")
        elif struct_code == "DR-03":
            if prog < 0.50:
                phase, tension, target_dur, desired_scales = "FALSE_CALM", 0.30, rng.uniform(2.6, 3.4), ("WS", "MS")
            elif prog < 0.64:
                phase, tension, target_dur, desired_scales = "UNEASY_SIGNALS", 0.72, rng.uniform(0.65, 0.95), ("ECU", "CU")
            elif prog < 0.86:
                phase, tension, target_dur, desired_scales = "TWIST_REVEAL", 0.96, rng.uniform(0.95, 1.45), ("CU", "ECU")
            else:
                phase, tension, target_dur, desired_scales = "SHOCK_HOLD", 0.65, rng.uniform(2.6, 3.8), ("ECU", "CU")
        elif struct_code == "DR-04":
            phase = "PRESSURE_START" if prog < 0.15 else ("HIGH_TENSION_RUN" if prog < 0.85 else "FINAL_BURST")
            tension = 0.72 + 0.26 * prog
            target_dur = rng.uniform(0.70, 1.35)
            desired_scales = ("MS", "CU", "ECU")
        elif struct_code == "DR-05":
            if prog < 0.30:
                phase, tension, target_dur, desired_scales = "INTROSPECTIVE", 0.30, rng.uniform(3.2, 4.2), ("MS", "CU")
            elif prog < 0.80:
                phase, tension, target_dur, desired_scales = "EMOTIONAL_BUILD", 0.45 + 0.48 * ((prog - 0.30) / 0.50), rng.uniform(1.8, 2.8), ("CU", "ECU")
            else:
                phase, tension, target_dur, desired_scales = "SILENCE_CLIMAX", 0.92, rng.uniform(2.8, 4.0), ("ECU", "CU")
        else:
            if prog < 0.12:
                phase, tension = "HOOK", 0.78
                target_dur = rng.uniform(1.8, 2.5)
                desired_scales = ("CU", "ECU")
            elif prog < 0.65:
                phase = "ESCALATION"
                tension = 0.35 + 0.50 * ((prog - 0.12) / 0.53)
                target_dur = 3.4 - 1.6 * tension + rng.uniform(-0.2, 0.2)
                desired_scales = ("MS", "CU") if tension < 0.65 else ("CU", "ECU")
            elif prog < 0.86:
                phase, tension = "CLIMAX", 0.95
                target_dur = rng.uniform(0.95, 1.45)
                desired_scales = ("CU", "ECU")
            else:
                phase, tension = "TWIST_HOLD", 0.60
                target_dur = rng.uniform(3.0, 4.2)
                desired_scales = ("ECU", "CU") if (total_duration - t) > 3.2 else ("WS", "MS")

        rem = total_duration - t
        dur = rem if rem <= target_dur + 0.9 else round(max(0.85, target_dur), 2)

        desired_role = None
        if prev and prev["camera_role"] == "CHARACTER_A":
            desired_role = "CHARACTER_B"
        elif prev and prev["camera_role"] == "CHARACTER_B":
            desired_role = "CHARACTER_A"

        def _score(c: Dict[str, Any]) -> float:
            s = 0.0
            if c["shot_scale"] in desired_scales:
                s += 3.5
            if desired_role and c["camera_role"] == desired_role:
                s += 3.2
            s += float(c["emotion_score"]) * tension * 3.0
            if c["name"] not in used:
                s += 1.8
            if prev is not None:
                if c["name"] == prev["name"]:
                    s -= 20.0
                if c["shot_scale"] == prev["shot_scale"] and c["camera_role"] == prev["camera_role"]:
                    s -= 12.0
            return s + rng.uniform(0.0, 0.2)

        chosen = max(enriched_pool, key=_score)
        used.add(chosen["name"])
        if prev and chosen["shot_scale"] == prev["shot_scale"] and chosen["camera_role"] == prev["camera_role"]:
            jump_cuts += 1
        if prev and {prev["camera_role"], chosen["camera_role"]} == {"CHARACTER_A", "CHARACTER_B"}:
            srs_pairs += 1

        if phase == "HOOK" and idx == 1:
            split, reason = "STRAIGHT", f"DRAMA HOOK — mở trực diện cảm xúc cao (emo={chosen['emotion_score']:.2f})"
        elif phase == "CLIMAX":
            split, reason = "J-CUT -0.30s", f"DRAMA CLIMAX (tension={tension:.2f}) — Shot-Reverse-Shot {chosen['camera_role']}"
            split_edits += 1
        elif phase == "TWIST_HOLD":
            split, reason = "L-CUT +0.70s", "DRAMA TWIST HOLD — Dramatic Pause giữ khoảng lặng chốt cảm xúc"
            split_edits += 1
        else:
            split = "J-CUT -0.35s" if (idx % 3 == 0) else "STRAIGHT"
            if split != "STRAIGHT":
                split_edits += 1
            reason = f"DRAMA ESCALATION (tension={tension:.2f}) — {chosen['camera_role']}"

        cuts.append(_make_cut_record(idx, chosen, t, t + dur, fps, phase, split, reason))
        prev = chosen
        t = round(t + dur, 4)
        idx += 1

    return cuts, {
        "mode": "drama_auto",
        "narrative_structure": struct_info,
        "total_v1_cuts": len(cuts),
        "avg_shot_sec": round(total_duration / max(1, len(cuts)), 2),
        "jump_cuts": jump_cuts,
        "shot_reverse_shot": srs_pairs,
        "split_edits": split_edits,
    }


def _resolve_talkshow_camera_map(
    enriched_pool: List[Dict[str, Any]],
    timeline_tracks: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], bool]:
    """
    Ánh xạ 3 góc máy Talk Show (CAM_WIDE, CAM_HOST, CAM_GUEST) + danh sách B-Roll:
      - Kiểu 2 (Timeline Multicam): ưu tiên lấy từ V1(Wide), V2(Host), V3(Guest) đang có sẵn trên Timeline.
      - Kiểu 1 (Bin/Media Files): tìm theo từ khóa tên file/Bin, hoặc gán tự động 3 clip đầu làm Wide/Host/Guest.
    Trả về `(cam_clips, broll_pool, is_synced_multicam)`.
    """
    cam_clips: Dict[str, Dict[str, Any]] = {}
    is_synced = False

    # Kiểu 2: Timeline Multicam sẵn có V1/V2/V3
    if isinstance(timeline_tracks, dict):
        v_tracks = timeline_tracks.get("video") or {}
        if v_tracks.get("1") and v_tracks.get("2"):
            v1_first = classify_clip_shot_metadata(v_tracks["1"][0], 0)
            v2_first = classify_clip_shot_metadata(v_tracks["2"][0], 1)
            v3_first = classify_clip_shot_metadata(v_tracks["3"][0], 2) if v_tracks.get("3") else v1_first
            v1_first["shot_scale"], v1_first["camera_role"] = "WS", "CAM_WIDE"
            v2_first["shot_scale"], v2_first["camera_role"] = "CU", "CAM_HOST"
            v3_first["shot_scale"], v3_first["camera_role"] = "CU", "CAM_GUEST"
            cam_clips = {"CAM_WIDE": v1_first, "CAM_HOST": v2_first, "CAM_GUEST": v3_first}
            is_synced = True

    # Kiểu 1: Từ Bin/Media Pool
    if not cam_clips:
        for role in ("CAM_WIDE", "CAM_HOST", "CAM_GUEST"):
            found = next((c for c in enriched_pool if c.get("camera_role") == role), None)
            if found:
                cam_clips[role] = found
        # Fallback nếu clip chưa đặt tên theo chuẩn CAM_WIDE/HOST/GUEST
        remaining = [c for c in enriched_pool if c not in cam_clips.values()]
        for role in ("CAM_WIDE", "CAM_HOST", "CAM_GUEST"):
            if role not in cam_clips:
                if remaining:
                    pick = dict(remaining.pop(0))
                    pick["camera_role"] = role
                    pick["shot_scale"] = "WS" if role == "CAM_WIDE" else "CU"
                    cam_clips[role] = pick
                else:
                    cam_clips[role] = enriched_pool[0]

    cam_names = {c.get("name") for c in cam_clips.values()}
    broll_pool = [c for c in enriched_pool if c.get("camera_role") == "BROLL" and c.get("name") not in cam_names]
    if not broll_pool:
        broll_pool = [c for c in enriched_pool if c.get("name") not in cam_names]

    return cam_clips, broll_pool, is_synced


def _plan_talkshow_auto(
    enriched_pool: List[Dict[str, Any]],
    audio_items: List[Dict[str, Any]],
    total_duration: float,
    fps: float,
    seed: int,
    timeline_tracks: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """TALK SHOW tự động (cả Kiểu 1 Bin Files & Kiểu 2 Timeline Multicam V1/V2/V3 + A1/A2)."""
    cam_clips, broll_pool, is_synced = _resolve_talkshow_camera_map(enriched_pool, timeline_tracks)
    raw_segs = analyze_talkshow_audio_segments(audio_items, total_duration, timeline_tracks, seed=seed)

    min_shot = 2.5
    max_hold = 13.0
    jcut_lead = 0.20
    reaction_dur = 2.6

    # Lọc Hysteresis chống Ping-Pong (nuốt các câu ừ/à < 1.2s)
    filtered: List[Dict[str, Any]] = []
    suppressed = 0
    for seg in raw_segs:
        dur = float(seg["t_end"]) - float(seg["t_start"])
        if filtered and seg["active_speaker"] in ("HOST", "GUEST") and dur < 1.2:
            filtered[-1]["t_end"] = seg["t_end"]
            suppressed += 1
        elif filtered and filtered[-1]["active_speaker"] == seg["active_speaker"]:
            filtered[-1]["t_end"] = seg["t_end"]
        else:
            filtered.append(dict(seg))

    v1_cuts: List[Dict[str, Any]] = []
    v2_brolls: List[Dict[str, Any]] = []
    idx = 1
    broll_idx = 0
    reaction_cuts = 0
    wide_resets = 0
    dead_air = 0

    # Mở đầu 2.5s bằng CAM_WIDE
    first_end = min(2.5, total_duration)
    v1_cuts.append(_make_cut_record(
        idx, cam_clips["CAM_WIDE"], 0.0, first_end, fps,
        "INTRO_WIDE", "STRAIGHT", "TALK SHOW mở màn 2-Shot Wide thiết lập trường quay",
        sync_source_to_timeline=is_synced,
    ))
    cur_t = first_end
    cur_role = "CAM_WIDE"
    idx += 1

    role_lookup = {
        "HOST": "CAM_HOST",
        "GUEST": "CAM_GUEST",
        "CROSSTALK": "CAM_WIDE",
        "SILENCE": "CAM_WIDE",
    }

    for seg in filtered:
        s_start = max(cur_t, float(seg["t_start"]))
        s_end = min(total_duration, float(seg["t_end"]))
        if s_end - s_start < 0.25:
            continue

        spk = seg["active_speaker"]
        target_role = role_lookup.get(spk, "CAM_WIDE")
        split_tag = "STRAIGHT"
        if target_role != cur_role and spk in ("HOST", "GUEST") and s_start >= 2.5:
            lead_t = max(v1_cuts[-1]["record_in_sec"] + min_shot, s_start - jcut_lead)
            if lead_t < s_start:
                v1_cuts[-1]["record_out_sec"] = round(lead_t, 4)
                v1_cuts[-1]["record_out_frame"] = int(round(lead_t * fps))
                v1_cuts[-1]["duration_frames"] = max(1, v1_cuts[-1]["record_out_frame"] - v1_cuts[-1]["record_in_frame"])
                v1_cuts[-1]["duration_sec"] = round(v1_cuts[-1]["duration_frames"] / fps, 4)
                s_start = round(lead_t, 4)
            split_tag = f"J-CUT -{jcut_lead:.2f}s"

        seg_len = s_end - s_start

        if spk == "SILENCE":
            dead_air += 1
            v1_cuts.append(_make_cut_record(
                idx, cam_clips["CAM_WIDE"], s_start, s_end, fps,
                "DEAD_AIR_WIDE", "STRAIGHT", f"Khoảng lặng {seg_len:.1f}s -> Wide thở (Dead-Air Marker)",
                sync_source_to_timeline=is_synced,
            ))
            cur_role = "CAM_WIDE"
            cur_t = s_end
            idx += 1
            continue

        if spk == "CROSSTALK":
            v1_cuts.append(_make_cut_record(
                idx, cam_clips["CAM_WIDE"], s_start, s_end, fps,
                "CROSSTALK_WIDE", "STRAIGHT", "2 mic nói đè / cùng cười -> Safety Wide 2-Shot",
                sync_source_to_timeline=is_synced,
            ))
            cur_role = "CAM_WIDE"
            cur_t = s_end
            idx += 1
            continue

        # Độc thoại dài > max_hold -> chèn Reaction L-Cut + B-Roll V2 + Safety Wide Reset
        if seg_len > max_hold:
            t_r1 = round(s_start + 6.0, 2)
            v1_cuts.append(_make_cut_record(
                idx, cam_clips[target_role], s_start, t_r1, fps,
                f"SPEAKER_{spk}", split_tag, f"TALK SHOW độc thoại {spk} (phần mở ý)",
                sync_source_to_timeline=is_synced,
            ))
            idx += 1

            listener = "HOST" if spk == "GUEST" else "GUEST"
            l_role = role_lookup[listener]
            t_r2 = round(min(s_end - 2.5, t_r1 + reaction_dur), 2)
            v1_cuts.append(_make_cut_record(
                idx, cam_clips[l_role], t_r1, t_r2, fps,
                f"REACTION_{listener}", "L-CUT +0.50s",
                f"Reaction Cut {listener} (L-Cut giữ tiếng {spk})",
                sync_source_to_timeline=is_synced,
            ))
            reaction_cuts += 1
            idx += 1

            t_w1 = round(max(t_r2 + 3.0, s_end - 3.5), 2)
            v1_cuts.append(_make_cut_record(
                idx, cam_clips[target_role], t_r2, t_w1, fps,
                f"SPEAKER_{spk}", "STRAIGHT", f"Quay lại {spk} chốt ý chính",
                sync_source_to_timeline=is_synced,
            ))
            idx += 1

            if broll_pool and (t_w1 - t_r2) >= 2.8:
                br = broll_pool[broll_idx % len(broll_pool)]
                broll_idx += 1
                v2_brolls.append(_make_cut_record(
                    len(v2_brolls) + 1, br, t_r2 + 0.4, min(t_w1, t_r2 + 3.8), fps,
                    "BROLL_OVERLAY", "MUTE_V2", "Chèn B-Roll minh họa lên Track V2",
                    track_index=2, sync_source_to_timeline=False,
                ))

            if s_end - t_w1 >= 2.0:
                v1_cuts.append(_make_cut_record(
                    idx, cam_clips["CAM_WIDE"], t_w1, s_end, fps,
                    "WIDE_RESET", "L-CUT +0.40s", f"Max Hold ({max_hold:.0f}s) -> Safety Wide Reset",
                    sync_source_to_timeline=is_synced,
                ))
                wide_resets += 1
                cur_role = "CAM_WIDE"
                idx += 1
            else:
                cur_role = target_role
        else:
            v1_cuts.append(_make_cut_record(
                idx, cam_clips[target_role], s_start, s_end, fps,
                f"SPEAKER_{spk}", split_tag, f"Active Speaker = {spk} (Hysteresis >= {min_shot}s)",
                sync_source_to_timeline=is_synced,
            ))
            cur_role = target_role
            idx += 1

        cur_t = s_end

    metrics = {
        "mode": "talkshow_multicam_timeline" if is_synced else "talkshow_bin_files",
        "total_v1_cuts": len(v1_cuts),
        "total_v2_brolls": len(v2_brolls),
        "suppressed_pingpong": suppressed,
        "reaction_cuts": reaction_cuts,
        "wide_resets": wide_resets,
        "dead_air_markers": dead_air,
    }
    return v1_cuts, v2_brolls, metrics


def plan_narrative_from_context(
    ctx: Dict[str, Any],
    style: str = "story",
    seed: int = 42,
    shotlist_path: str = "",
) -> Dict[str, Any]:
    """
    Điểm vào hợp nhất cho `plan_timeline.py` khi `style in ("story", "drama", "talkshow")`.
    Trả về dict `plan` tương thích 100% với `build_timeline.py` & `print_cut_plan_summary()`.
    """
    st = str(style or "story").strip().lower()
    tl = ctx.get("timeline") or {}
    fps = float(tl.get("fps") or 24.0)
    raw_clips = ctx.get("clips") or []
    audio_items = ctx.get("audio") or []
    timeline_tracks = ctx.get("timeline_tracks")

    if not raw_clips and isinstance(timeline_tracks, dict):
        for t_items in (timeline_tracks.get("video") or {}).values():
            raw_clips.extend(t_items or [])
    if not raw_clips:
        raise RuntimeError("Kho source chưa có clip video nào để dựng!")

    enriched_pool = [classify_clip_shot_metadata(c, i) for i, c in enumerate(raw_clips)]

    # Tính tổng thời lượng từ audio hoặc timeline
    total_dur = float(tl.get("duration_sec") or 0.0)
    if total_dur <= 1.0 and audio_items:
        total_dur = sum(float(a.get("duration_sec") or (int(a.get("duration_frames") or 0) / fps)) for a in audio_items)
    # Bảo vệ: nếu đang chạy STORY/DRAMA mà A1 đang dính file audio quá ngắn (< 15s) trong khi kho có >= 6 clip,
    # tự động mở rộng thời lượng tự nhiên theo số lượng clip (trung bình ~5.0s/clip, tối đa 180s) để không nén nát câu chuyện.
    if st in ("story", "drama") and total_dur < 15.0 and len(enriched_pool) >= 6:
        total_dur = min(180.0, round(len(enriched_pool) * 5.0, 2))
    elif total_dur <= 1.0:
        total_dur = 60.0

    # Kiểm tra Shotlist (.json / .md) nếu người dùng có chọn
    shotlist = parse_shotlist_file(shotlist_path) if shotlist_path else []
    v2_brolls: List[Dict[str, Any]] = []

    if shotlist:
        print(f"    [Shotlist] Đã nạp {len(shotlist)} dòng cấu trúc từ: {Path(shotlist_path).name}")
        v1_cuts, v2_brolls, metrics = _plan_from_shotlist(
            shotlist, enriched_pool, fps=fps, seed=seed, sync_multicam=(st == "talkshow")
        )
        if v1_cuts:
            total_dur = v1_cuts[-1]["record_out_sec"]
    elif st == "drama":
        v1_cuts, metrics = _plan_drama_auto(enriched_pool, total_dur, fps=fps, seed=seed)
        _ns = metrics.get("narrative_structure") or {}
        if _ns:
            print(f"    [Narrative DRAMA] Cấu trúc tự nhận diện: {_ns.get('code')} — {_ns.get('name')} ({_ns.get('reason')})")
    elif st == "talkshow":
        v1_cuts, v2_brolls, metrics = _plan_talkshow_auto(
            enriched_pool, audio_items, total_dur, fps=fps, seed=seed, timeline_tracks=timeline_tracks
        )
    else:
        v1_cuts, metrics = _plan_story_auto(enriched_pool, total_dur, fps=fps, seed=seed)
        _ns = metrics.get("narrative_structure") or {}
        if _ns:
            print(f"    [Narrative STORY] Cấu trúc tự nhận diện: {_ns.get('code')} — {_ns.get('name')} ({_ns.get('reason')})")

    # Tạo Timeline Markers đánh dấu các pha & điểm J/L-Cut
    markers: List[Dict[str, Any]] = []
    seen_phase = None
    for c in v1_cuts:
        ph = c.get("phase", "")
        if ph != seen_phase:
            markers.append({
                "frame_id": c["record_in_frame"],
                "frame": c["record_in_frame"],
                "color": c.get("clip_color", "Cyan"),
                "name": f"{st.upper()}: {ph}",
                "note": c.get("reason", ""),
            })
            seen_phase = ph
        elif c.get("audio_split") and c["audio_split"] != "STRAIGHT":
            markers.append({
                "frame_id": c["record_in_frame"],
                "frame": c["record_in_frame"],
                "color": "Yellow",
                "name": c["audio_split"],
                "note": c.get("reason", ""),
            })

    # Bảo đảm mọi cú cắt có đầy đủ khóa thời gian chuẩn cho print_cut_plan_summary / build_from_plan
    for idx_cut, c in enumerate(v1_cuts, start=1):
        if "cut_index" not in c:
            c["cut_index"] = idx_cut
        if "timeline_in_sec" not in c:
            c["timeline_in_sec"] = float(c.get("record_in_sec", round(int(c.get("record_in_frame", 0)) / fps, 4)))
        if "timeline_out_sec" not in c:
            c["timeline_out_sec"] = float(c.get("record_out_sec", round(int(c.get("record_out_frame", 0)) / fps, 4)))
        if "duration_frames" not in c:
            c["duration_frames"] = max(1, int(c.get("record_out_frame", 1)) - int(c.get("record_in_frame", 0)))
        if "section" not in c:
            c["section"] = str(c.get("phase") or st)
        if "beats_count" not in c:
            c["beats_count"] = 0
        if "cut_reason" not in c:
            c["cut_reason"] = str(c.get("reason") or c.get("phase") or st)

    total_frames = v1_cuts[-1]["record_out_frame"] if v1_cuts else int(round(total_dur * fps))

    # Thống kê đoạn (section_statistics) & độ đa dạng source tương thích 100% với plan_cuts.print_cut_plan_summary
    sec_stats: Dict[str, Dict[str, Any]] = {}
    clip_use_counts: Dict[str, int] = {}
    for c in v1_cuts:
        sec_k = str(c.get("section") or c.get("phase") or st)
        dur_c = float(c.get("duration_sec") or (int(c.get("duration_frames", 1)) / fps))
        st_entry = sec_stats.setdefault(sec_k, {"cuts_count": 0, "total_duration_sec": 0.0})
        st_entry["cuts_count"] += 1
        st_entry["total_duration_sec"] = round(st_entry["total_duration_sec"] + dur_c, 4)
        ck = str(c.get("media_id") or c.get("file_path") or c.get("clip_name") or "")
        if ck:
            clip_use_counts[ck] = clip_use_counts.get(ck, 0) + 1

    # Xây danh sách segments audio chuẩn (có đủ record_offset_frames, duration_frames, audio_file, audio_name...)
    plan_segments: List[Dict[str, Any]] = []
    if audio_items:
        cursor_a_f = 0
        for idx_a, a in enumerate(audio_items):
            a_off = int(a.get("record_offset_frames", a.get("record_start_frame", cursor_a_f)) or 0)
            a_dur_f = int(a.get("duration_frames") or round(float(a.get("duration_sec") or 0.0) * fps) or total_frames)
            a_dur_f = max(1, a_dur_f)
            a_name = str(a.get("name") or Path(str(a.get("file_path") or f"{st}_audio_{idx_a + 1}")).name)
            plan_segments.append({
                "segment_index": idx_a,
                "label": a_name,
                "audio_name": a_name,
                "audio_file": str(a.get("file_path") or ""),
                "audio_media_id": str(a.get("media_id") or ""),
                "bpm": 0.0,
                "start_sec": round(a_off / fps, 4),
                "start_offset_sec": float(a.get("start_offset_sec", 0.0) or 0.0),
                "record_offset_frames": a_off,
                "duration_frames": a_dur_f,
                "duration_sec": round(a_dur_f / fps, 4),
                "num_cuts": len(v1_cuts) if idx_a == 0 else 0,
            })
            cursor_a_f = a_off + a_dur_f

    plan: Dict[str, Any] = {
        "style": st,
        "timeline_fps": fps,
        "fps": fps,
        "total_duration_sec": round(total_frames / fps, 4),
        "total_frames": total_frames,
        "total_timeline_frames": total_frames,
        "total_cuts": len(v1_cuts),
        "unique_sources_used": len(clip_use_counts),
        "unique_sources_available": len(enriched_pool),
        "max_clip_reuse": max(clip_use_counts.values()) if clip_use_counts else 0,
        "section_statistics": sec_stats,
        "cuts": v1_cuts,
        "broll_cuts": v2_brolls,
        "markers": markers,
        "sections": [],
        "segments": plan_segments,
        "audio_tracks": audio_items,
        "shotlist_path": str(shotlist_path or ""),
        "shotlist_used": bool(shotlist),
        "narrative_metrics": metrics,
        "source_bin": ctx.get("source_bin"),
        "source_sub_bins": ctx.get("source_sub_bins"),
        "target": {
            "mode": "current_timeline",
            "timeline_name": tl.get("name", "Timeline 01"),
            "timeline_unique_id": tl.get("unique_id"),
            "timeline_start_frame": int(tl.get("start_frame", 86400)),
            "draft_dir": tl.get("draft_dir", ""),
        },
    }
    return plan
