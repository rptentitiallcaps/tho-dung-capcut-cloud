#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
plan_timeline.py — Lập Cut-List cho TIMELINE / DRAFT ĐANG CÓ SẴN NHẠC (CapCut / Resolve)
========================================================================================
Đầu vào : capcut_context.json (từ capcut_context.py) hoặc timeline_context.json
Xử lý   : phân tích từng clip nhạc trên timeline (analyze_music) -> luật cắt Deep House (plan_cuts)
          kho clip dùng chung cho cả timeline (không lặp cảnh giữa các bài)
Đầu ra  : cut_list.json + music_analysis_<n>.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Dict, Optional

from analyze_music import analyze_deep_house_track
from plan_cuts import (
    CROSS_DISSOLVE_MODES,
    DEFAULT_STYLE,
    STYLES,
    catalog_from_clip_list,
    create_multi_segment_plan,
    print_cut_plan_summary,
)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def plan_from_context(
    ctx: Dict,
    style: str = DEFAULT_STYLE,
    work_dir: Optional[str] = None,
    min_source_duration: float = 2.0,
    handle_in: float = 1.0,
    handle_out: float = 1.0,
    avoid_repeat: int = 6,
    seed: int = 7,
    fixed_bpm: Optional[float] = None,
    trim_ratio: float = 0.15,
    group_by_location: Optional[bool] = None,
    reuse_analysis: bool = True,
    cross_dissolve: str = "auto",
    dissolve_duration_sec: Optional[float] = None,
    intro_source_a: bool = False,
    source_a_folders: Optional[list] = None,
    preserve_seed: bool = False,
    shotlist_path: str = "",
) -> Dict:
    st_low = str(style or DEFAULT_STYLE).strip().lower()
    if st_low == "story" or (shotlist_path and os.path.isfile(str(shotlist_path))):
        from narrative_edit import plan_narrative_from_context
        return plan_narrative_from_context(
            ctx,
            style="story",
            seed=seed,
            shotlist_path=str(shotlist_path or ""),
        )

    tl = ctx["timeline"]
    fps = float(tl["fps"])
    segments = []
    for i, a in enumerate(ctx["audio"]):
        dur_sec = int(a["duration_frames"]) / fps
        offset_sec = float(a.get("start_offset_sec", a.get("source_start_sec", 0.0)))
        cached_path = Path(work_dir) / f"music_analysis_{i + 1}.json" if work_dir else None
        md = None
        genre_prof = "relax_wave" if style in ("relax", "wave_relax", "classical_relax") else "deep_house"
        if reuse_analysis and cached_path and cached_path.exists():
            try:
                cand = json.loads(cached_path.read_text(encoding="utf-8"))
                if cand.get("audio_name") == a["name"] and cand.get("genre_profile", "deep_house") == genre_prof:
                    md = cand
                    print(f"  [{i + 1}/{len(ctx['audio'])}] Dùng lại phân tích có sẵn: {a['name']} (BPM {md['bpm']})")
            except Exception:
                md = None
        if md is None:
            print(f"  [{i + 1}/{len(ctx['audio'])}] Phân tích ({genre_prof}): {a['name']} ({dur_sec:.1f}s, offset {offset_sec}s)")
            md = analyze_deep_house_track(
                a["file_path"],
                max_duration=dur_sec,
                start_offset=offset_sec,
                fixed_bpm=fixed_bpm,
                genre_profile=genre_prof,
            )
            secs = " > ".join(f"{s['type']}({s['num_bars']})" for s in md["sections"])
            print(f"        BPM {md['bpm']} | {md['total_bars']} bars | {secs}")
            if cached_path:
                cached_path.write_text(json.dumps(md, indent=2, ensure_ascii=False), encoding="utf-8")

        segments.append({
            "music_data": md,
            "record_offset_frames": int(a["record_offset_frames"]),
            "duration_frames": int(a["duration_frames"]),
            "label": a["name"],
            "audio_media_id": a.get("media_id", ""),
        })

    catalog = catalog_from_clip_list(ctx["clips"], min_duration=min_source_duration)
    if not catalog:
        raise RuntimeError("Kho source không có clip video nào đủ dài")
    plan = create_multi_segment_plan(
        segments, catalog, timeline_fps=fps, style=style,
        handle_in_sec=handle_in, handle_out_sec=handle_out, avoid_repeat_window=avoid_repeat, seed=seed,
        trim_ratio=trim_ratio, group_by_location=group_by_location,
        cross_dissolve=cross_dissolve, dissolve_duration_sec=dissolve_duration_sec,
        intro_source_a=intro_source_a, source_a_folders=source_a_folders,
        preserve_seed=preserve_seed,
    )
    plan["source_bin"] = ctx.get("source_bin")
    plan["source_sub_bins"] = ctx.get("source_sub_bins")
    plan["target"] = {
        "mode": "current_timeline",
        "timeline_name": tl["name"],
        "timeline_unique_id": tl.get("unique_id"),
        "timeline_start_frame": int(tl.get("start_frame", 0)),
        "draft_dir": tl.get("draft_dir", ""),
    }
    return plan


def main() -> None:
    ap = argparse.ArgumentParser(description="Lập cut-list Deep House / Relax cho timeline / CapCut draft")
    ap.add_argument("--context", default="capcut_context.json")
    ap.add_argument("--output", "-o", default="cut_list.json")
    ap.add_argument("--style", choices=STYLES, default=DEFAULT_STYLE)
    ap.add_argument("--cross-dissolve", choices=list(CROSS_DISSOLVE_MODES), default="auto",
                    help="Tùy chọn chèn Cross Dissolve ('Kết hợp'): auto (tự bật cho nhạc relax) | smart | all | none")
    ap.add_argument("--dissolve-duration", type=float, default=None,
                    help="Thời lượng Cross Dissolve cố định (giây, VD: 0.8). Mặc định tự động 0.5s-1.0s theo phân đoạn")
    ap.add_argument("--min-source-duration", type=float, default=2.0)
    ap.add_argument("--handle-in", type=float, default=1.0, help="Giây tối thiểu bỏ ở đầu clip")
    ap.add_argument("--handle-out", type=float, default=1.0, help="Giây tối thiểu bỏ ở cuối clip")
    ap.add_argument("--trim-ratio", type=float, default=0.15, help="Tỉ lệ bỏ ở mỗi đầu clip (0.15 = 15%%)")
    ap.add_argument("--group-by-location", action=argparse.BooleanOptionalAction, default=None,
                    help="Gom cảnh theo địa danh (mặc định: bật với relax / chill_relax)")
    ap.add_argument("--avoid-repeat", type=int, default=6)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--fixed-bpm", type=float, default=None)
    args = ap.parse_args()

    with open(args.context, "r", encoding="utf-8") as f:
        ctx = json.load(f)
    work_dir = os.path.dirname(os.path.abspath(args.output))
    plan = plan_from_context(ctx, style=args.style, work_dir=work_dir, min_source_duration=args.min_source_duration,
                             handle_in=args.handle_in, handle_out=args.handle_out, avoid_repeat=args.avoid_repeat,
                             seed=args.seed, fixed_bpm=args.fixed_bpm, trim_ratio=args.trim_ratio,
                             group_by_location=args.group_by_location,
                             cross_dissolve=args.cross_dissolve, dissolve_duration_sec=args.dissolve_duration)
    print_cut_plan_summary(plan, preview=15)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=2, ensure_ascii=True)
    print(f"[OK] Cut-list -> {os.path.abspath(args.output)}")


if __name__ == "__main__":
    main()

