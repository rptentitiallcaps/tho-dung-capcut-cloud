#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_sfx.py — Hệ thống Phân loại Cảnh Thiên Nhiên 3 Lớp Local & Chèn Tự Động SFX (A2/A3)
========================================================================================
Dùng chung 1:1 cho cả 3 phiên bản Thợ Dựng:
  - Thợ Dựng — Resolve (`Tho_Dung_Resolve_Standalone`)
  - Thợ Dựng — CapCut Cloud (`Tho_Dung_CapCut_Cloud`)
  - Thợ Dựng — CapCut Standalone (`Tho_Dung_Standalone`)

Kiến trúc 3 lớp nhận diện (100% Local, không gọi API ngoài):
  - Lớp 1: Ngữ nghĩa tên file / tên Bin (Regex Việt-Anh) + Negative Guard (chặn nội thất/hoạt hình/thành phố)
  - Lớp 2: Đặc trưng thị giác Local (HSV 3 tầng + texture + chuyển động lưới 4x3 từ motion_zoom.py)
  - Lớp 3: Local Zero-Shot CLIP Vision ONNX (`onnxruntime` CPU ~35ms/still, nạp từ thư mục dùng chung
           `%LocalAppData%\\ThoDungShared\\models\\` hoặc `models/clip_vision/`, tự fallback an toàn nếu chưa cài)

Bộ lập lịch SFX chuẩn điện ảnh (`plan_sfx_for_cuts`):
  - Confidence Gate (>= 0.65): Không chắc chắn -> bỏ trống, tuyệt đối không chèn nhầm.
  - Region Merging + Gap Bridging (< 2.5s): Gom các shot liền kề cùng nhóm thành 1 vùng âm thanh liền mạch.
  - Pre-lap (0.4s) & Tail Fade (0.8s) + Fade-in 0.8s / Fade-out 1.2s.
  - 2 Track độc lập: A2 (Ambient Bed) và A3 (Detail/Spot SFX).
  - Music-Aware Leveling: Đo RMS nhạc nền A1, tự hạ thêm -4 dB tại đoạn cao trào/drop.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

SFX_CLASSIFIER_VERSION = "sfx_cls_v1"
SUPPORTED_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"}

SFX_CATEGORIES: List[Dict[str, Any]] = [
    {"id": "waterfall",      "name_vi": "Thác nước",          "default_layer": "spot", "default_db": -18.0},
    {"id": "stream_river",   "name_vi": "Suối / Sông chảy",   "default_layer": "bed",  "default_db": -20.0},
    {"id": "ocean_waves",    "name_vi": "Biển / Sóng vỗ",     "default_layer": "bed",  "default_db": -21.0},
    {"id": "forest_birds",   "name_vi": "Rừng / Tiếng chim",  "default_layer": "bed",  "default_db": -20.0},
    {"id": "wind_mountain",  "name_vi": "Gió núi / Flycam",   "default_layer": "bed",  "default_db": -22.0},
    {"id": "rain_storm",     "name_vi": "Mưa / Sấm xa",       "default_layer": "bed",  "default_db": -20.0},
    {"id": "fire_camp",      "name_vi": "Lửa trại / Lò sưởi", "default_layer": "spot", "default_db": -19.0},
    {"id": "night_crickets", "name_vi": "Đêm / Dế kêu",       "default_layer": "bed",  "default_db": -22.0},
]
SFX_CATEGORY_MAP: Dict[str, Dict[str, Any]] = {c["id"]: c for c in SFX_CATEGORIES}

SFX_LEVEL_OFFSETS_DB: Dict[str, float] = {
    "off": -999.0,
    "soft": -4.0,     # ~ -24 dB
    "medium": 0.0,    # ~ -20 dB
    "strong": +4.0,   # ~ -16 dB
}

# ── Lớp 1: Từ điển Regex Việt/Anh + Danh sách chặn âm tính (Negative Guard) ──
NEGATIVE_SCENE_REGEX = re.compile(
    r"(?:\b|[-_])("
    r"indoor|interior|room|bedroom|kitchen|livingroom|office|studio|classroom|hospital|"
    r"city|urban|traffic|street|highway|car|subway|mall|shop|store|cafe|restaurant|"
    r"cartoon|anime|animation|pixar|3d|noel|christmas|xmas|santa|cookie|"
    r"talkshow|interview|podcast|stage|concert|club|bar|wedding|portrait|selfie|"
    r"trong[_-]?nha|phong[_-]?khach|bep|van[_-]?phong|thanh[_-]?pho|hoat[_-]?hinh|giang[_-]?sinh"
    r")(?:\b|[-_])",
    re.IGNORECASE,
)

CATEGORY_KEYWORD_REGEX: Dict[str, re.Pattern] = {
    "waterfall": re.compile(
        r"(?:\b|[-_])(waterfall|waterfalls|cascade|falls|thac|thac[_-]?nuoc)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "stream_river": re.compile(
        r"(?:\b|[-_])(stream|river|creek|brook|rapids|flowing[_-]?water|suoi|dong[_-]?suoi|con[_-]?song)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "ocean_waves": re.compile(
        r"(?:\b|[-_])(ocean|sea|wave|waves|beach|coast|coastline|shore|surf|island|lagoon|reef|maldives|positano|ibiza|phiphi|bali|bien|bai[_-]?bien|song[_-]?bien)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "forest_birds": re.compile(
        r"(?:\b|[-_])(forest|jungle|woods|woodland|rainforest|canopy|trees|foliage|bamboo|pine|bird|birds|rung|khu[_-]?rung|rung[_-]?cay|chim)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "wind_mountain": re.compile(
        r"(?:\b|[-_])(mountain|mountains|peak|summit|ridge|valley|cliff|highland|meadow|clouds|fog|mist|nui|dinh[_-]?nui|thung[_-]?lung|may|deo)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "rain_storm": re.compile(
        r"(?:\b|[-_])(rain|raining|rainy|storm|thunder|drizzle|downpour|puddle|mua|con[_-]?mua|bao)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "fire_camp": re.compile(
        r"(?:\b|[-_])(campfire|fireplace|bonfire|fire|flame|flames|ember|lua[_-]?trai|lo[_-]?suoi|ngon[_-]?lua)(?:\b|[-_])",
        re.IGNORECASE,
    ),
    "night_crickets": re.compile(
        r"(?:\b|[-_])(night[_-]?sky|starry|milky[_-]?way|stars|camping[_-]?night|cricket|firefly|ban[_-]?dem|sao[_-]?dem)(?:\b|[-_])",
        re.IGNORECASE,
    ),
}

# Prompts chuẩn cho Lớp 3 (CLIP Vision ONNX) — gồm 8 nhóm thiên nhiên + 4 nhóm âm tính
CLIP_PROMPT_LABELS: List[Tuple[str, str]] = [
    ("waterfall",      "a natural waterfall with white rushing water cascading down rocks"),
    ("stream_river",   "a clear mountain stream or river flowing over stones in nature"),
    ("ocean_waves",    "ocean waves crashing on a sandy beach or turquoise sea coastline"),
    ("forest_birds",   "a lush green forest canopy with tall trees and nature foliage"),
    ("wind_mountain",  "aerial mountain peaks, misty valley, clouds and wide open sky"),
    ("rain_storm",     "heavy rain falling outdoors with wet surfaces and stormy clouds"),
    ("fire_camp",      "a glowing wooden campfire or warm crackling fire flames"),
    ("night_crickets", "a quiet outdoor starry night sky over nature landscape"),
    ("NONE",           "an indoor room, house interior, kitchen, shop, or office"),
    ("NONE",           "a modern city street, cars, buildings, and urban traffic"),
    ("NONE",           "a 3D cartoon animation character or indoor festive scene"),
    ("NONE",           "a studio portrait, interview, or indoor stage performance"),
]


# ==============================================================================
# 1. QUẢN LÝ KHO SFX (`sfx_library/` + `sfx_manifest.json`)
# ==============================================================================

def get_default_sfx_library_dir(app_root: Optional[Path] = None) -> Path:
    base = Path(app_root) if app_root else Path(__file__).resolve().parent
    return base / "sfx_library"


def get_shared_clip_model_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app) / "ThoDungShared" / "models" / "clip_vision"


def probe_audio_duration_sec_safe(file_path: str) -> float:
    if not file_path or not os.path.isfile(file_path):
        return 0.0
    try:
        import av
        with av.open(file_path) as container:
            if container.duration and container.duration > 0:
                return round(float(container.duration) / 1_000_000.0, 3)
            for s in container.streams:
                if s.type == "audio" and s.duration and s.time_base:
                    return round(float(s.duration * s.time_base), 3)
    except Exception:
        pass
    try:
        import wave
        with wave.open(file_path, "rb") as wf:
            fr = wf.getframerate()
            if fr > 0:
                return round(float(wf.getnframes()) / float(fr), 3)
    except Exception:
        pass
    return 0.0


def ensure_sfx_library_structure(lib_dir: Path) -> Dict[str, Any]:
    """Tạo sẵn đầy đủ cây 8 thư mục SFX và file `sfx_manifest.json` (không bao giờ xóa file cũ)."""
    lib_dir.mkdir(parents=True, exist_ok=True)
    for cat in SFX_CATEGORIES:
        (lib_dir / cat["id"]).mkdir(parents=True, exist_ok=True)

    manifest_path = lib_dir / "sfx_manifest.json"
    manifest: Dict[str, Any] = {"version": 1, "items": []}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                manifest = loaded
        except Exception:
            pass

    # Đồng bộ tự động các file có thật trên đĩa (kể cả khi người dùng tự copy tay vào thư mục)
    by_rel: Dict[str, Dict[str, Any]] = {}
    valid_items: List[Dict[str, Any]] = []
    for it in manifest.get("items", []):
        rel = str(it.get("rel_path") or "").replace("\\", "/")
        if not rel:
            continue
        full = lib_dir / rel
        if full.is_file():
            it["rel_path"] = rel
            by_rel[rel.lower()] = it
            valid_items.append(it)

    changed = len(valid_items) != len(manifest.get("items", []))
    for cat in SFX_CATEGORIES:
        cid = cat["id"]
        cdir = lib_dir / cid
        for fp in sorted(cdir.iterdir()):
            if not fp.is_file() or fp.suffix.lower() not in SUPPORTED_AUDIO_EXTS:
                continue
            rel = f"{cid}/{fp.name}"
            if rel.lower() in by_rel:
                continue
            dur = probe_audio_duration_sec_safe(str(fp))
            sid = f"sfx_{cid}_{hashlib.sha1(rel.encode('utf-8')).hexdigest()[:8]}"
            rec = {
                "id": sid,
                "category": cid,
                "name": fp.name,
                "rel_path": rel,
                "layer": cat["default_layer"],
                "gain_db": float(cat["default_db"]),
                "duration_sec": dur,
                "enabled": True,
                "loopable": dur >= 4.0,
            }
            valid_items.append(rec)
            by_rel[rel.lower()] = rec
            changed = True

    manifest["version"] = 1
    manifest["items"] = valid_items
    if changed or not manifest_path.is_file():
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def add_sfx_files_to_library(lib_dir: Path, category: str, src_files: List[str]) -> Dict[str, Any]:
    if category not in SFX_CATEGORY_MAP:
        raise ValueError(f"Nhóm SFX không hợp lệ: {category}")
    manifest = ensure_sfx_library_structure(lib_dir)
    cat_info = SFX_CATEGORY_MAP[category]
    cat_dir = lib_dir / category
    added: List[Dict[str, Any]] = []
    skipped: List[str] = []

    for src in src_files:
        sp = Path(src)
        if not sp.is_file() or sp.suffix.lower() not in SUPPORTED_AUDIO_EXTS:
            skipped.append(str(src))
            continue
        dur = probe_audio_duration_sec_safe(str(sp))
        if dur < 0.2:
            skipped.append(f"{sp.name} (lỗi decode hoặc quá ngắn)")
            continue
        dst = cat_dir / sp.name
        if dst.exists() and dst.resolve() != sp.resolve():
            stem, ext = sp.stem, sp.suffix
            idx = 2
            while (cat_dir / f"{stem}_{idx}{ext}").exists():
                idx += 1
            dst = cat_dir / f"{stem}_{idx}{ext}"
        if not dst.exists() or dst.resolve() != sp.resolve():
            shutil.copy2(sp, dst)
        rel = f"{category}/{dst.name}"
        sid = f"sfx_{category}_{hashlib.sha1(rel.encode('utf-8')).hexdigest()[:8]}"
        if not any(it.get("rel_path", "").lower() == rel.lower() for it in manifest["items"]):
            rec = {
                "id": sid,
                "category": category,
                "name": dst.name,
                "rel_path": rel,
                "layer": cat_info["default_layer"],
                "gain_db": float(cat_info["default_db"]),
                "duration_sec": dur,
                "enabled": True,
                "loopable": dur >= 4.0,
            }
            manifest["items"].append(rec)
            added.append(rec)

    (lib_dir / "sfx_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"added": added, "skipped": skipped, "manifest": manifest}


def update_sfx_item(lib_dir: Path, sfx_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    manifest = ensure_sfx_library_structure(lib_dir)
    for it in manifest["items"]:
        if it.get("id") == sfx_id:
            if "enabled" in updates:
                it["enabled"] = bool(updates["enabled"])
            if "layer" in updates and updates["layer"] in ("bed", "spot"):
                it["layer"] = updates["layer"]
            if "gain_db" in updates:
                it["gain_db"] = max(-40.0, min(0.0, float(updates["gain_db"])))
            break
    (lib_dir / "sfx_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def remove_sfx_item(lib_dir: Path, sfx_id: str, delete_file: bool = True) -> Dict[str, Any]:
    manifest = ensure_sfx_library_structure(lib_dir)
    kept = []
    for it in manifest["items"]:
        if it.get("id") == sfx_id:
            if delete_file and it.get("rel_path"):
                fp = lib_dir / it["rel_path"]
                try:
                    if fp.is_file():
                        fp.unlink()
                except Exception:
                    pass
            continue
        kept.append(it)
    manifest["items"] = kept
    (lib_dir / "sfx_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


# ==============================================================================
# 2. BỘ PHÂN LOẠI CẢNH THIÊN NHIÊN 3 LỚP (LOCAL)
# ==============================================================================

def classify_layer1_semantic(clip_name: str, bin_name: str = "") -> Tuple[str, float, str]:
    """Lớp 1: Phân loại tức thời bằng tên file & tên Bin + Negative Guard."""
    text = f"{bin_name} {Path(clip_name or '').stem}".lower()
    if NEGATIVE_SCENE_REGEX.search(text):
        return "NONE", 1.0, "L1:negative_guard"
    for cat_id, rx in CATEGORY_KEYWORD_REGEX.items():
        m = rx.search(text)
        if m:
            return cat_id, 0.88, f"L1:keyword:{m.group(1)}"
    return "NONE", 0.0, "L1:no_keyword"


def classify_layer2_visual(
    frame_bgr: Optional[np.ndarray],
    motion_info: Optional[Dict[str, Any]] = None,
) -> Tuple[str, float, str]:
    """Lớp 2: Phân tích HSV 3 tầng (Trên/Giữa/Dưới) + chuyển động cục bộ từ motion_zoom."""
    if frame_bgr is None or frame_bgr.size == 0:
        return "NONE", 0.0, "L2:no_frame"

    img = cv2.resize(frame_bgr, (160, 90), interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    sat = np.where(mx > 1e-4, (mx - mn) / np.maximum(mx, 1e-4), 0.0)

    H = img.shape[0]
    top_sl = slice(0, H // 3)
    bot_sl = slice(H // 2, H)

    aqua_mask = (b > r + 0.03) & (g > r + 0.02) & (sat > 0.14)
    deep_blue_mask = (b > r + 0.07) & (b > g + 0.01) & (sat > 0.16)
    foliage_mask = (g > b + 0.04) & (g >= r - 0.03) & (sat > 0.15) & (y > 0.08) & (y < 0.85)
    white_foam_mask = (y > 0.72) & (sat < 0.16)
    sky_top_mask = ((b > r + 0.04) | (y > 0.68)) & (sat < 0.45)
    fire_mask = (r > 0.78) & (g > 0.35) & (g < 0.82) & (b < 0.30)

    aqua_frac = float(np.mean(aqua_mask))
    blue_bot = float(np.mean((aqua_mask | deep_blue_mask)[bot_sl]))
    foliage_frac = float(np.mean(foliage_mask))
    foam_bot = float(np.mean(white_foam_mask[bot_sl]))
    sky_top = float(np.mean(sky_top_mask[top_sl]))
    fire_frac = float(np.mean(fire_mask))
    p50 = float(np.percentile(y, 50))
    p98 = float(np.percentile(y, 98))

    m = motion_info or {}
    patch_spd = float(m.get("patch_speed_pct_s") or m.get("bg_speed_pct_s") or 0.0)
    is_static = bool(m.get("is_static", False))
    locked_ratio = float(m.get("locked_ratio") or 0.0)

    scores: Dict[str, float] = {}
    # 1. Ocean / Beach
    if blue_bot > 0.28 or (aqua_frac > 0.24 and foam_bot > 0.04):
        sc = 0.55 + min(0.25, blue_bot * 0.45) + (0.08 if foam_bot > 0.05 else 0.0) + (0.06 if patch_spd > 0.4 else 0.0)
        scores["ocean_waves"] = min(0.90, sc)
    # 2. Waterfall / Stream (bọt trắng + lá cây/đá + nước chảy mạnh trên nền đứng yên)
    if foam_bot > 0.08 and foliage_frac > 0.18 and blue_bot < 0.25:
        if patch_spd > 0.8 and (is_static or locked_ratio >= 0.30):
            scores["waterfall"] = min(0.84, 0.58 + foam_bot * 0.8 + foliage_frac * 0.3)
        else:
            scores["stream_river"] = min(0.76, 0.52 + foam_bot * 0.6 + foliage_frac * 0.3)
    # 3. Forest / Trees
    if foliage_frac > 0.36 and blue_bot < 0.20:
        scores["forest_birds"] = min(0.86, 0.52 + foliage_frac * 0.55)
    # 4. Wind / Mountain / Aerial
    if sky_top > 0.48 and not is_static and blue_bot < 0.25 and foliage_frac < 0.35:
        scores["wind_mountain"] = min(0.74, 0.50 + sky_top * 0.30)
    # 5. Campfire / Fireplace
    if fire_frac > 0.04 and p50 < 0.24 and p98 > 0.88:
        scores["fire_camp"] = min(0.82, 0.60 + fire_frac * 1.5)

    if not scores:
        return "NONE", 0.0, "L2:no_match"
    best_cat, best_sc = max(scores.items(), key=lambda kv: kv[1])
    return best_cat, round(best_sc, 3), f"L2:visual(aqua={aqua_frac:.2f},fol={foliage_frac:.2f},foam={foam_bot:.2f})"


class LocalClipVisionClassifier:
    """Lớp 3: Zero-Shot CLIP Vision ONNX chạy CPU (lazy-load, fallback an toàn nếu chưa có model)."""

    def __init__(self, model_dir: Optional[Path] = None) -> None:
        self.model_dir = Path(model_dir) if model_dir else get_shared_clip_model_dir()
        self._sess = None
        self._text_emb: Optional[np.ndarray] = None
        self._input_name: str = ""
        self._checked = False
        self._available = False
        self._status_msg = "Chưa nạp model ONNX"

    def find_model_files(self) -> Tuple[Optional[Path], Optional[Path]]:
        search_dirs = [
            self.model_dir,
            Path(__file__).resolve().parent / "models" / "clip_vision",
        ]
        for d in search_dirs:
            if not d.is_dir():
                continue
            onnx_cands = list(d.glob("*.onnx"))
            npz_cands = list(d.glob("*text_emb*.npz"))
            if onnx_cands and npz_cands:
                return onnx_cands[0], npz_cands[0]
        return None, None

    def get_status(self) -> Dict[str, Any]:
        onnx_p, npz_p = self.find_model_files()
        ready = bool(onnx_p and npz_p)
        return {
            "available": ready,
            "model_dir": str(self.model_dir),
            "onnx_path": str(onnx_p) if onnx_p else "",
            "emb_path": str(npz_p) if npz_p else "",
            "message": "Sẵn sàng (3 lớp: Tên file + Thị giác + CLIP)" if ready else "Chưa nạp model ONNX (đang chạy Lớp 1 + 2)",
        }

    def _ensure_loaded(self) -> bool:
        if self._checked:
            return self._available
        self._checked = True
        onnx_p, npz_p = self.find_model_files()
        if not onnx_p or not npz_p:
            self._available = False
            return False
        try:
            import onnxruntime as ort
            self._sess = ort.InferenceSession(str(onnx_p), providers=["CPUExecutionProvider"])
            self._input_name = self._sess.get_inputs()[0].name
            data = np.load(str(npz_p))
            emb = data["embeddings"].astype(np.float32)
            norms = np.linalg.norm(emb, axis=-1, keepdims=True) + 1e-8
            self._text_emb = emb / norms
            self._available = True
            return True
        except Exception as exc:
            self._status_msg = f"Lỗi nạp ONNX: {exc}"
            self._available = False
            return False

    def classify(self, frame_bgr: Optional[np.ndarray]) -> Tuple[str, float, str]:
        if frame_bgr is None or not self._ensure_loaded() or self._sess is None or self._text_emb is None:
            return "NONE", 0.0, "L3:unavailable"
        try:
            rgb = cv2.cvtColor(cv2.resize(frame_bgr, (224, 224), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
            mean = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
            std = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
            inp = ((rgb - mean) / std).transpose(2, 0, 1)[None, ...]
            out = self._sess.run(None, {self._input_name: inp})[0][0].astype(np.float32)
            out = out / (np.linalg.norm(out) + 1e-8)
            logits = (out @ self._text_emb.T) * 20.0
            logits = logits - np.max(logits)
            probs = np.exp(logits) / np.sum(np.exp(logits))
            best_i = int(np.argmax(probs))
            best_cat = CLIP_PROMPT_LABELS[best_i][0]
            best_prob = float(probs[best_i])
            return best_cat, round(best_prob, 3), f"L3:clip_onnx({best_cat}={best_prob:.2f})"
        except Exception as exc:
            return "NONE", 0.0, f"L3:err:{exc}"


_GLOBAL_CLIP_CLS = LocalClipVisionClassifier()


def _read_sample_frame_bgr(file_path: str, sample_sec: float = 1.5) -> Optional[np.ndarray]:
    if not file_path or not os.path.isfile(file_path):
        return None
    cap = cv2.VideoCapture(file_path)
    if not cap.isOpened():
        return None
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        tot = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fidx = min(max(0, int(round(sample_sec * fps))), max(0, tot - 2)) if tot > 2 else 0
        cap.set(cv2.CAP_PROP_POS_FRAMES, fidx)
        ok, fr = cap.read()
        return fr if ok else None
    finally:
        cap.release()


def classify_clip_3layer(
    clip_name: str,
    file_path: str = "",
    bin_name: str = "",
    still_path: str = "",
    motion_info: Optional[Dict[str, Any]] = None,
    sample_sec: float = 1.5,
) -> Dict[str, Any]:
    """Chạy tuần tự 3 lớp phân loại (L1 -> L2 -> L3) với cổng an toàn Negative Guard."""
    c1, sc1, r1 = classify_layer1_semantic(clip_name, bin_name)
    if r1 == "L1:negative_guard":
        return {"category": "NONE", "confidence": 1.0, "layer": "L1", "reason": r1}
    if c1 != "NONE" and sc1 >= 0.80:
        return {"category": c1, "confidence": sc1, "layer": "L1", "reason": r1}

    frame_bgr = None
    if still_path and os.path.isfile(still_path):
        frame_bgr = cv2.imread(still_path)
    if frame_bgr is None and file_path:
        frame_bgr = _read_sample_frame_bgr(file_path, sample_sec=sample_sec)

    c2, sc2, r2 = classify_layer2_visual(frame_bgr, motion_info=motion_info)
    if c2 != "NONE" and sc2 >= 0.65:
        return {"category": c2, "confidence": sc2, "layer": "L2", "reason": r2}

    c3, sc3, r3 = _GLOBAL_CLIP_CLS.classify(frame_bgr)
    if c3 != "NONE" and sc3 >= 0.55:
        return {"category": c3, "confidence": sc3, "layer": "L3", "reason": r3}
    if c3 == "NONE" and sc3 >= 0.55 and r3.startswith("L3:clip_onnx"):
        return {"category": "NONE", "confidence": sc3, "layer": "L3", "reason": r3}

    if c2 != "NONE" and sc2 > 0.0:
        return {"category": c2, "confidence": sc2, "layer": "L2", "reason": r2}
    return {"category": "NONE", "confidence": 0.0, "layer": "NONE", "reason": "no_nature_match"}


# ==============================================================================
# 3. SFX TIMELINE PLANNER (GOM VÙNG + GAP BRIDGE + FADE + MUSIC LEVELING)
# ==============================================================================

def _compute_music_rms_profile(audio_path: str, total_dur: float, step_sec: float = 1.0) -> List[float]:
    if not audio_path or not os.path.isfile(audio_path) or total_dur <= 0.5:
        return []
    try:
        import av
        bins_n = max(1, int(math.ceil(total_dur / step_sec)))
        acc = np.zeros(bins_n, dtype=np.float64)
        cnt = np.zeros(bins_n, dtype=np.int64)
        with av.open(audio_path) as container:
            astream = next((s for s in container.streams if s.type == "audio"), None)
            if astream is None:
                return []
            resampler = av.AudioResampler(format="fltp", layout="mono", rate=8000)
            sample_pos = 0
            for frame in container.decode(astream):
                for rf in resampler.resample(frame):
                    arr = rf.to_ndarray().reshape(-1).astype(np.float64)
                    if arr.size == 0:
                        continue
                    b_idx = int((sample_pos / 8000.0) / step_sec)
                    if 0 <= b_idx < bins_n:
                        acc[b_idx] += float(np.mean(arr * arr))
                        cnt[b_idx] += 1
                    sample_pos += arr.size
        rms = np.sqrt(np.where(cnt > 0, acc / np.maximum(1, cnt), 0.0))
        return [round(float(v), 5) for v in rms]
    except Exception:
        return []


def plan_sfx_for_cuts(
    cuts: List[Dict[str, Any]],
    lib_dir: Path,
    auto_sfx_mode: str = "off",
    motion_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    music_audio_path: str = "",
    seed: int = 42,
    confidence_gate: float = 0.65,
    gap_bridge_sec: float = 2.5,
) -> Dict[str, Any]:
    """
    Phân tích 3 lớp trên `cuts`, gom vùng liền kề, bắc cầu khe hở < 2.5s,
    áp Pre-lap / Tail Fade và chọn file từ `sfx_library/` theo seed.
    """
    mode = str(auto_sfx_mode or "off").strip().lower()
    if mode not in SFX_LEVEL_OFFSETS_DB or mode == "off" or not cuts:
        return {"enabled": False, "mode": "off", "placements": [], "missing_categories": {}, "classified_cuts": 0}

    level_offset_db = SFX_LEVEL_OFFSETS_DB[mode]
    manifest = ensure_sfx_library_structure(lib_dir)
    by_cat: Dict[str, List[Dict[str, Any]]] = {c["id"]: [] for c in SFX_CATEGORIES}
    for it in manifest.get("items", []):
        if it.get("enabled", True) and it.get("category") in by_cat:
            full_p = lib_dir / it["rel_path"]
            if full_p.is_file():
                rec = dict(it)
                rec["abs_path"] = str(full_p.resolve())
                by_cat[it["category"]].append(rec)

    mcache = motion_cache or {}
    tagged: List[Dict[str, Any]] = []
    total_dur = 0.0
    for c in cuts:
        t0 = float(c.get("record_in_sec", c.get("timeline_in_sec", 0.0)) or 0.0)
        t1 = float(c.get("record_out_sec", c.get("timeline_out_sec", t0 + float(c.get("duration_sec", 0.0) or 0.0))) or t0)
        total_dur = max(total_dur, t1)
        fp = str(c.get("file_path") or "")
        fp_k = os.path.normpath(fp).lower() if fp else ""
        res = classify_clip_3layer(
            clip_name=str(c.get("clip_name") or c.get("name") or Path(fp).name),
            file_path=fp,
            bin_name=str(c.get("bin_name") or c.get("scene_group") or ""),
            still_path=str(c.get("still_path") or ""),
            motion_info=mcache.get(fp_k),
            sample_sec=float(c.get("source_in_sec") or 1.0) + 0.5,
        )
        cat = res["category"] if (res["category"] != "NONE" and res["confidence"] >= confidence_gate) else "NONE"
        tagged.append({
            "t0": t0,
            "t1": t1,
            "category": cat,
            "confidence": res["confidence"],
            "layer_src": res["layer"],
            "reason": res["reason"],
        })

    # 1. Region Merging + Gap Bridging (< 2.5s)
    regions: List[Dict[str, Any]] = []
    for item in tagged:
        if item["category"] == "NONE":
            continue
        if (
            regions
            and regions[-1]["category"] == item["category"]
            and (item["t0"] - regions[-1]["t1"]) <= gap_bridge_sec
        ):
            regions[-1]["t1"] = max(regions[-1]["t1"], item["t1"])
            regions[-1]["conf_sum"] += item["confidence"]
            regions[-1]["count"] += 1
        else:
            regions.append({
                "category": item["category"],
                "t0": item["t0"],
                "t1": item["t1"],
                "conf_sum": item["confidence"],
                "count": 1,
                "layer_src": item["layer_src"],
            })

    # 2. Music RMS Leveling (nếu có nhạc nền A1)
    rms_prof = _compute_music_rms_profile(music_audio_path, total_dur, step_sec=1.0)
    rms_med = float(np.median(rms_prof)) if rms_prof else 0.0

    rng = random.Random(seed)
    rr_idx: Dict[str, int] = {}
    placements: List[Dict[str, Any]] = []
    missing_cats: Dict[str, int] = {}

    for reg in regions:
        cat = reg["category"]
        pool = by_cat.get(cat) or []
        if not pool:
            missing_cats[cat] = missing_cats.get(cat, 0) + 1
            continue

        # Xoay vòng file trong nhóm để không lặp liên tiếp
        idx = rr_idx.get(cat, 0)
        chosen = pool[idx % len(pool)]
        rr_idx[cat] = idx + 1

        # Pre-lap 0.4s & Tail 0.8s (khóa trong [0, total_dur])
        start_s = max(0.0, round(reg["t0"] - 0.4, 3))
        end_s = min(total_dur, round(reg["t1"] + 0.8, 3))
        max_avail = max(0.1, round(total_dur - start_s, 3))
        dur_s = round(min(max_avail, max(0.8, end_s - start_s)), 3)

        # Music-aware ducking: đoạn nhạc cao trào (> 1.25x median RMS) hạ thêm -4 dB
        duck_db = 0.0
        if rms_prof and rms_med > 1e-5:
            i0 = max(0, min(len(rms_prof) - 1, int(start_s)))
            i1 = max(i0 + 1, min(len(rms_prof), int(math.ceil(end_s))))
            seg_rms = float(np.mean(rms_prof[i0:i1]))
            if seg_rms > rms_med * 1.25:
                duck_db = -4.0

        gain_db = round(max(-36.0, min(-6.0, float(chosen.get("gain_db", -20.0)) + level_offset_db + duck_db)), 1)
        src_dur = float(chosen.get("duration_sec") or 10.0)
        max_off = max(0.0, src_dur - dur_s - 0.5)
        src_in = round(rng.uniform(0.0, max_off), 3) if max_off > 0.5 else 0.0
        track_num = 2 if chosen.get("layer", "bed") == "bed" else 3

        placements.append({
            "sfx_id": chosen["id"],
            "sfx_name": chosen["name"],
            "file_path": chosen["abs_path"],
            "category": cat,
            "layer": chosen.get("layer", "bed"),
            "audio_track": track_num,
            "record_in_sec": start_s,
            "record_out_sec": round(start_s + dur_s, 3),
            "duration_sec": dur_s,
            "source_in_sec": src_in,
            "fade_in_sec": min(0.8, round(dur_s * 0.25, 2)),
            "fade_out_sec": min(1.2, round(dur_s * 0.30, 2)),
            "gain_db": gain_db,
            "confidence": round(reg["conf_sum"] / max(1, reg["count"]), 3),
            "layer_src": reg["layer_src"],
        })

    return {
        "enabled": True,
        "mode": mode,
        "placements": placements,
        "missing_categories": missing_cats,
        "classified_cuts": len(tagged),
        "regions_found": len(regions),
    }


def render_faded_sfx_clip_wav(
    placement: Dict[str, Any],
    cache_dir: Path,
    max_cache_mb: float = 150.0,
) -> Optional[str]:
    """
    Render sẵn đoạn SFX đã cắt + loop mượt + fade-in/out + gain dB ra file WAV tạm
    cho DaVinci Resolve (đảm bảo 100% có fade mượt mà không phụ thuộc Resolve Audio Fade API).
    """
    src_path = str(placement.get("file_path") or "")
    if not src_path or not os.path.isfile(src_path):
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    sig = f"{src_path}|{placement['source_in_sec']}|{placement['duration_sec']}|{placement['fade_in_sec']}|{placement['fade_out_sec']}|{placement['gain_db']}"
    out_wav = cache_dir / f"sfx_{hashlib.sha1(sig.encode('utf-8')).hexdigest()[:12]}.wav"
    if out_wav.is_file() and out_wav.stat().st_size > 1000:
        return str(out_wav)

    try:
        import av
        import wave

        sr = 48000
        dur = float(placement["duration_sec"])
        target_n = max(1, int(round(dur * sr)))
        src_in = float(placement.get("source_in_sec") or 0.0)
        chunks: List[np.ndarray] = []
        with av.open(src_path) as container:
            astream = next((s for s in container.streams if s.type == "audio"), None)
            if astream is None:
                return None
            resampler = av.AudioResampler(format="flt", layout="stereo", rate=sr)
            for frame in container.decode(astream):
                for rf in resampler.resample(frame):
                    arr = rf.to_ndarray().reshape(-1, 2).astype(np.float32)
                    if arr.size > 0:
                        chunks.append(arr)
        if not chunks:
            return None
        full_pcm = np.vstack(chunks)
        start_i = min(max(0, int(round(src_in * sr))), max(0, len(full_pcm) - 1))
        seg = full_pcm[start_i:]
        if len(seg) < target_n:
            reps = int(math.ceil(target_n / max(1, len(full_pcm)))) + 1
            seg = np.vstack([seg] + [full_pcm] * reps)
        seg = seg[:target_n].copy()

        # Gain dB + smooth cosine fade-in / fade-out
        gain_lin = float(10.0 ** (float(placement.get("gain_db", -20.0)) / 20.0))
        seg *= gain_lin
        fi_n = min(target_n // 2, max(1, int(round(float(placement.get("fade_in_sec", 0.8)) * sr))))
        fo_n = min(target_n // 2, max(1, int(round(float(placement.get("fade_out_sec", 1.2)) * sr))))
        fi_env = (0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fi_n, dtype=np.float32)))[:, None]
        fo_env = (0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, fo_n, dtype=np.float32)))[:, None]
        seg[:fi_n] *= fi_env
        seg[-fo_n:] *= fo_env

        pcm16 = (np.clip(seg, -1.0, 1.0) * 32767.0).astype(np.int16)
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())

        # LRU cleanup nếu cache > max_cache_mb
        wavs = sorted(cache_dir.glob("sfx_*.wav"), key=lambda p: p.stat().st_mtime)
        total_b = sum(p.stat().st_size for p in wavs)
        lim_b = int(max_cache_mb * 1024 * 1024)
        while total_b > lim_b and len(wavs) > 2:
            old = wavs.pop(0)
            total_b -= old.stat().st_size
            try:
                old.unlink()
            except Exception:
                pass
        return str(out_wav)
    except Exception:
        return None
