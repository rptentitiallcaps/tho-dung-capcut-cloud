#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
analyze_music.py — Phân tích nhạc Deep House (Beat, Bar/Ô nhịp 4/4, Phrase/Đoạn nhạc)
====================================================================================
Trích xuất:
  1. BPM chuẩn xác (tối ưu cho dải nhịp Deep House 116 - 128 BPM, hỗ trợ mọi tempo)
  2. Danh sách Beats (vị trí giây, thứ tự phách 1-2-3-4 trong ô nhịp, lực Kick, năng lượng)
  3. Danh sách Bars / Ô nhịp 4/4 (start, end, duration, RMS energy, Sub-bass, High-freq)
  4. Phân đoạn cấu trúc bài nhạc (Sections: intro, groove, buildup, drop, breakdown, outro)
  5. Danh sách Onset Peaks (điểm nhấn trống/chuyển đoạn mạnh)

Hỗ trợ Dual-Engine:
  - Engine 1 (SciPy + NumPy + PyAV/Wave/FFmpeg): Tích hợp sẵn thuật toán lọc đa băng tần
    (Sub-Bass Kick 30-140Hz, Mid Groove 140-2500Hz, High Hat/Riser 2500-9500Hz), không cần cài thêm thư viện ngoài.
  - Engine 2 (Librosa): Tự động kích hoạt nếu truyền cờ `--engine librosa` và máy đã cài librosa.

Cách dùng:
  python analyze_music.py --audio "path/to/deephouse.mp3" --output "music_analysis.json"
"""

from __future__ import annotations
import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ═════════════════════════════════════════════════════════════════════════════
# 1. AUDIO DECODER (PyAV / Wave / Librosa / FFmpeg Fallback)
# ═════════════════════════════════════════════════════════════════════════════

def load_audio_mono(
    audio_path: str,
    target_sr: int = 22050,
    max_duration: Optional[float] = None,
) -> Tuple[np.ndarray, int]:
    """
    Đọc file âm thanh bất kỳ (.mp3, .wav, .flac, .m4a, .mp4, .mov) về mảng mono float32 [-1.0, 1.0].
    Ưu tiên: PyAV (av) -> wave (nếu là WAV PCM) -> librosa -> ffmpeg CLI.
    """
    path = Path(audio_path)
    if not path.exists():
        raise FileNotFoundError(f"Không tìm thấy file nhạc: {audio_path}")

    # Cách 1: Dùng PyAV (av) — rất nhanh, hỗ trợ hầu hết mọi codec MP3/WAV/AAC/MP4
    try:
        import av
        container = av.open(str(path))
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams:
            raise ValueError(f"File không có luồng âm thanh (audio stream): {audio_path}")
        stream = audio_streams[0]
        resampler = av.AudioResampler(format="fltp", layout="mono", rate=target_sr)

        chunks: List[np.ndarray] = []
        total_samples = 0
        max_samples = int(max_duration * target_sr) if max_duration else None

        for frame in container.decode(stream):
            resampled_frames = resampler.resample(frame)
            if not isinstance(resampled_frames, list):
                resampled_frames = [resampled_frames] if resampled_frames is not None else []
            for rf in resampled_frames:
                arr = rf.to_ndarray()[0].astype(np.float32)
                chunks.append(arr)
                total_samples += len(arr)
            if max_samples and total_samples >= max_samples:
                break

        container.close()
        if chunks:
            y = np.concatenate(chunks)
            if max_samples:
                y = y[:max_samples]
            peak = np.max(np.abs(y))
            if peak > 1e-6:
                y = y / peak
            return y, target_sr
    except Exception:
        pass

    # Cách 2: Dùng librosa nếu đã cài
    try:
        import librosa
        y, sr = librosa.load(str(path), sr=target_sr, mono=True, duration=max_duration)
        peak = np.max(np.abs(y))
        if peak > 1e-6:
            y = y / peak
        return y.astype(np.float32), sr
    except Exception:
        pass

    # Cách 3: Đọc trực tiếp nếu là file .wav chuẩn PCM
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                sr = wf.getframerate()
                n_channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                n_frames = wf.getnframes()
                if max_duration:
                    n_frames = min(n_frames, int(max_duration * sr))
                raw = wf.readframes(n_frames)

            if sampwidth == 2:
                data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            elif sampwidth == 4:
                data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
            else:
                data = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) / 128.0 - 1.0

            if n_channels > 1:
                data = data.reshape(-1, n_channels).mean(axis=1)

            if sr != target_sr:
                num_out = int(round(len(data) * float(target_sr) / sr))
                data = signal.resample(data, num_out).astype(np.float32)

            peak = np.max(np.abs(data))
            if peak > 1e-6:
                data = data / peak
            return data, target_sr
        except Exception:
            pass

    # Cách 4: Fallback qua FFmpeg CLI (chạy ngầm không hiện cửa sổ CMD)
    no_win_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    ffmpeg_candidates = []
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        apps_dir = Path(local_app) / "CapCut" / "Apps"
        if apps_dir.exists():
            for sub in sorted(apps_dir.iterdir(), key=lambda p: p.name, reverse=True):
                cand_ff = sub / "ffmpeg.exe"
                if cand_ff.exists():
                    ffmpeg_candidates.append(str(cand_ff))
    try:
        import imageio_ffmpeg
        ffmpeg_candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    ffmpeg_candidates.extend([
        "ffmpeg",
        r"C:\Program Files\Red Giant\Trapcode Suite\Tools\ffmpeg.exe",
    ])
    ffmpeg_bin = None
    for cand in ffmpeg_candidates:
        try:
            subprocess.run(
                [cand, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                creationflags=no_win_flag,
            )
            ffmpeg_bin = cand
            break
        except Exception:
            continue

    if ffmpeg_bin is None:
        raise RuntimeError(
            "Không thể đọc file âm thanh (thiếu PyAV, librosa và ffmpeg). "
            "Hãy cài đặt `pip install av` hoặc `pip install librosa`."
        )

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_wav = tmp.name

    try:
        cmd = [ffmpeg_bin, "-y"]
        if max_duration:
            cmd += ["-t", str(max_duration)]
        cmd += ["-i", str(path), "-ac", "1", "-ar", str(target_sr), "-vn", tmp_wav]
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            creationflags=no_win_flag,
        )
        return load_audio_mono(tmp_wav, target_sr=target_sr, max_duration=max_duration)
    finally:
        if os.path.exists(tmp_wav):
            try:
                os.remove(tmp_wav)
            except OSError:
                pass


def load_audio_segment(
    audio_path: str,
    target_sr: int = 22050,
    start_offset: float = 0.0,
    max_duration: Optional[float] = None,
) -> Tuple[np.ndarray, int]:
    """
    Đọc một đoạn [start_offset, start_offset + max_duration] của file âm thanh
    (dùng khi clip nhạc trên timeline bị trim đầu — Left Offset > 0).
    """
    start_offset = max(0.0, float(start_offset or 0.0))
    total_needed = (start_offset + max_duration) if max_duration else None
    y, sr = load_audio_mono(audio_path, target_sr=target_sr, max_duration=total_needed)
    if start_offset > 0:
        y = y[int(round(start_offset * sr)):]
    if max_duration:
        y = y[: int(round(max_duration * sr))]
    return y, sr


# ═════════════════════════════════════════════════════════════════════════════
# 2. MULTI-BAND DEEP HOUSE DSP ENGINE (Kick / Groove / High-Hat Separation)
# ═════════════════════════════════════════════════════════════════════════════

def _butter_bandpass(
    y: np.ndarray,
    sr: int,
    low_hz: float,
    high_hz: float,
    order: int = 4,
) -> np.ndarray:
    """Lọc thông dải Butterworth zero-phase (filtfilt)."""
    nyq = 0.5 * sr
    low = max(10.0, low_hz) / nyq
    high = min(nyq * 0.98, high_hz) / nyq
    if low >= high:
        return y.copy()
    sos = signal.butter(order, [low, high], btype="bandpass", output="sos")
    return signal.sosfiltfilt(sos, y).astype(np.float32)


def _frame_rms(x: np.ndarray, frame_length: int, hop_length: int) -> np.ndarray:
    """Tính đường bao năng lượng RMS theo cửa sổ trượt."""
    pad = frame_length // 2
    x_pad = np.pad(x, (pad, pad), mode="reflect")
    sq = x_pad ** 2
    window = np.ones(frame_length, dtype=np.float32) / float(frame_length)
    energy = np.convolve(sq, window, mode="valid")[::hop_length]
    return np.sqrt(np.maximum(energy, 1e-12)).astype(np.float32)


def _onset_envelope(rms_env: np.ndarray, smooth_win: int = 3) -> np.ndarray:
    """Tính Onset Strength Envelope (đạo hàm bậc 1 chỉnh lưu nửa chu kỳ + nén log)."""
    log_env = np.log1p(100.0 * rms_env)
    diff = np.diff(log_env, prepend=log_env[0])
    onset = np.maximum(0.0, diff)
    if smooth_win > 1:
        kernel = np.hanning(smooth_win * 2 + 1)
        kernel /= kernel.sum()
        onset = np.convolve(onset, kernel, mode="same")
    p99 = np.percentile(onset, 99) if len(onset) > 0 else 1.0
    if p99 > 1e-8:
        onset = onset / p99
    return onset.astype(np.float32)


def compute_multiband_features(
    y: np.ndarray,
    sr: int,
    hop_length: int = 512,
) -> Dict[str, np.ndarray]:
    """
    Phân tách tín hiệu Deep House thành 3 băng tần đặc trưng:
      - Bass / Kick band (30 - 140 Hz): Trống Kick 4/4 & Sub-bassline
      - Mid / Groove band (140 - 2500 Hz): Synth chords, pad, vocal
      - High / Hat & Riser band (2500 - 9500 Hz): Hi-hats, claps, white-noise risers
    """
    frame_length = hop_length * 4

    y_bass = _butter_bandpass(y, sr, 30.0, 140.0, order=4)
    y_mid = _butter_bandpass(y, sr, 140.0, 2500.0, order=4)
    y_high = _butter_bandpass(y, sr, 2500.0, 9500.0, order=4)

    rms_full = _frame_rms(y, frame_length, hop_length)
    rms_bass = _frame_rms(y_bass, frame_length, hop_length)
    rms_mid = _frame_rms(y_mid, frame_length, hop_length)
    rms_high = _frame_rms(y_high, frame_length, hop_length)

    onset_bass = _onset_envelope(rms_bass, smooth_win=2)
    onset_mid = _onset_envelope(rms_mid, smooth_win=2)
    onset_high = _onset_envelope(rms_high, smooth_win=2)

    # Trong Deep House, Kick drum (bass onset) quyết định nhịp chính (trọng số 60%),
    # kết hợp Mid (25%) và High hat/clap (15%)
    onset_combined = (0.60 * onset_bass + 0.25 * onset_mid + 0.15 * onset_high).astype(np.float32)
    p99 = np.percentile(onset_combined, 99) if len(onset_combined) > 0 else 1.0
    if p99 > 1e-8:
        onset_combined = onset_combined / p99

    return {
        "rms_full": rms_full,
        "rms_bass": rms_bass,
        "rms_mid": rms_mid,
        "rms_high": rms_high,
        "onset_bass": onset_bass,
        "onset_mid": onset_mid,
        "onset_high": onset_high,
        "onset_combined": onset_combined,
    }


# ═════════════════════════════════════════════════════════════════════════════
# 3. BPM, BEAT TRACKING & 4/4 DOWNBEAT (BAR) DETECTION
# ═════════════════════════════════════════════════════════════════════════════

def _refine_beat_grid(
    drive_env: np.ndarray,
    env_fps: float,
    phase: float,
    period: float,
    duration_sec: float,
    lock_period: bool = False,
    search_radius_sec: float = 0.06,
    iterations: int = 3,
) -> Tuple[float, float]:
    """
    Hồi quy tuyến tính (robust) vị trí đỉnh Kick quanh từng điểm lưới để tìm (phase, period) chính xác
    ở mức sub-frame. Trả về (phase_sec trong [0, period), period_sec).
    """
    n_frames = len(drive_env)
    radius = max(1, int(round(search_radius_sec * env_fps)))
    p0 = period
    for _ in range(iterations):
        ks, ts, ws = [], [], []
        n_beats = int((duration_sec - phase) / period) + 1
        for k in range(n_beats):
            t = phase + k * period
            c = int(round(t * env_fps))
            lo, hi = max(1, c - radius), min(n_frames - 2, c + radius)
            if hi <= lo:
                continue
            seg = drive_env[lo : hi + 1]
            j = int(np.argmax(seg))
            val = float(seg[j])
            if val < 0.30:
                continue
            f = lo + j
            # Nội suy parabol để lấy vị trí đỉnh sub-frame
            y0, y1, y2 = float(drive_env[f - 1]), float(drive_env[f]), float(drive_env[f + 1])
            den = (y0 - 2.0 * y1 + y2)
            delta = 0.5 * (y0 - y2) / den if abs(den) > 1e-9 else 0.0
            delta = float(np.clip(delta, -0.5, 0.5))
            ks.append(k)
            ts.append((f + delta) / env_fps)
            ws.append(val)
        if len(ks) < 16:
            break
        ks_a, ts_a, ws_a = np.array(ks, float), np.array(ts, float), np.array(ws, float)
        if lock_period:
            new_phase = float(np.average(ts_a - ks_a * period, weights=ws_a))
            new_period = period
        else:
            new_period, new_phase = np.polyfit(ks_a, ts_a, 1, w=ws_a)
            # Loại outlier (> 25ms) rồi fit lại
            resid = np.abs(ts_a - (new_phase + new_period * ks_a))
            keep = resid < 0.025
            if keep.sum() >= 16:
                new_period, new_phase = np.polyfit(ks_a[keep], ts_a[keep], 1, w=ws_a[keep])
            # Không cho lệch quá ±1.5% so với ước lượng autocorrelation
            if abs(new_period - p0) / p0 > 0.015:
                break
        period = float(new_period)
        phase = float(new_phase)

    phase = phase % period
    return phase, period


def _dft_mag(e: np.ndarray, env_fps: float, freqs_hz: np.ndarray, chunk: int = 64) -> np.ndarray:
    """|DFT| của đường bao onset tại các tần số tuỳ ý (phase-coherent trên toàn bài)."""
    t = np.arange(len(e), dtype=np.float64) / env_fps
    out = np.empty(len(freqs_hz), dtype=np.float64)
    for i in range(0, len(freqs_hz), chunk):
        f = np.asarray(freqs_hz[i : i + chunk], dtype=np.float64)
        out[i : i + chunk] = np.abs(np.exp(-2j * np.pi * np.outer(f, t)) @ e)
    return out


def _estimate_tempo_bar_comb(
    drive_env: np.ndarray,
    env_fps: float,
    bpm_min: float = 100.0,
    bpm_max: float = 135.0,
) -> Tuple[float, bool]:
    """
    Ước lượng tempo bằng "bar-harmonic comb" trên DFT phase-coherent của cả bài.

    Vì sao không dùng autocorrelation: nhạc house có bassline/hi-hat offbeat và pattern lặp theo ô nhịp,
    nên năng lượng chu kỳ trải trên các hài của TẦN SỐ Ô NHỊP (bpm/240 Hz). Đỉnh mạnh nhất hay rơi vào
    tỉ lệ 5:4 (vd 141.25 thay vì 113 BPM). Cộng có trọng số các hài k/4 * tempo (k = 1..8, nhấn k=4 là
    beat, k=8 là 1/8) chọn đúng tempo; sau đó tinh chỉnh 0.002 BPM. Nếu kết quả cách số nguyên < 0.04
    (tempo đặt trên DAW) thì làm tròn và khoá tempo.
    Trả về (bpm, locked).
    """
    e = drive_env.astype(np.float64) - float(np.mean(drive_env))
    cands = np.arange(bpm_min, bpm_max + 1e-9, 0.05)
    score = np.zeros(len(cands))
    for k, w in ((1, 0.3), (2, 0.6), (3, 0.25), (4, 1.2), (6, 0.3), (8, 0.7)):
        score += w * _dft_mag(e, env_fps, cands * k / 4.0 / 60.0)
    b0 = float(cands[int(np.argmax(score))])

    fine = np.arange(b0 - 0.15, b0 + 0.15, 0.002)
    sf = _dft_mag(e, env_fps, fine / 60.0) + 0.5 * _dft_mag(e, env_fps, fine * 2.0 / 60.0)
    bpm = float(fine[int(np.argmax(sf))])

    nearest = round(bpm)
    if abs(bpm - nearest) < 0.25:
        return float(nearest), True
    half = round(bpm * 2.0) / 2.0
    if abs(bpm - half) < 0.02:
        return float(half), True
    return round(bpm, 3), False


def estimate_bpm_and_beats(
    onset_combined: np.ndarray,
    onset_bass: np.ndarray,
    sr: int,
    hop_length: int = 512,
    bpm_min: float = 100.0,
    bpm_max: float = 135.0,
    bpm_prior_center: float = 122.0,
    bpm_prior_sigma: float = 8.0,
    fixed_bpm: Optional[float] = None,
) -> Tuple[float, np.ndarray]:
    """
    Ước lượng BPM chuẩn Deep House và tạo lưới Beat bám sát tiếng Kick thực tế.
    """
    env_fps = float(sr) / float(hop_length)
    n_frames = len(onset_combined)
    duration_sec = n_frames / env_fps

    # Trộn onset tổng hợp và onset bass để bắt nhịp 4/4 chắc nhất
    drive_env = 0.65 * onset_bass + 0.35 * onset_combined

    if fixed_bpm is not None and fixed_bpm > 0:
        best_bpm = float(fixed_bpm)
        tempo_locked = True
    else:
        best_bpm, tempo_locked = _estimate_tempo_bar_comb(drive_env, env_fps, bpm_min, bpm_max)

    # Tìm pha nhịp (beat phase offset) khớp nhất với chuỗi xung nhịp
    beat_period_sec = 60.0 / best_bpm
    beat_period_frames = beat_period_sec * env_fps
    n_phase_steps = max(32, int(round(beat_period_frames * 2)))
    phase_candidates = np.linspace(0.0, beat_period_sec, n_phase_steps, endpoint=False)

    best_phase = 0.0
    best_phase_score = -1e18
    for phase_sec in phase_candidates:
        beat_times = np.arange(phase_sec, duration_sec, beat_period_sec)
        frame_indices = np.clip(np.round(beat_times * env_fps).astype(int), 0, n_frames - 1)
        # Tính tổng cường độ onset tại các điểm lưới nhịp
        score = float(np.mean(drive_env[frame_indices]))
        if score > best_phase_score:
            best_phase_score = score
            best_phase = float(phase_sec)

    # Tinh chỉnh pha (và tempo nếu chưa khoá) bằng hồi quy tuyến tính trên các đỉnh Kick thực tế.
    # Nhạc Deep House sản xuất trên DAW có tempo cố định, nên t_beat(k) = phase + k * period.
    best_phase, beat_period_sec = _refine_beat_grid(
        drive_env, env_fps, best_phase, beat_period_sec, duration_sec,
        lock_period=tempo_locked,
    )
    best_bpm = round(60.0 / beat_period_sec, 3)

    # Khởi tạo lưới beat lý thuyết và thực hiện Local Peak Snapping (±28ms)
    # để beat khớp chính xác vào đỉnh transient của tiếng Kick nhưng vẫn giữ nhịp ổn định
    raw_beats = np.arange(best_phase, duration_sec, beat_period_sec)
    snap_radius_frames = max(1, int(round(0.028 * env_fps)))
    snapped_beats: List[float] = []

    for bt in raw_beats:
        center_f = int(round(bt * env_fps))
        lo = max(0, center_f - snap_radius_frames)
        hi = min(n_frames - 1, center_f + snap_radius_frames)
        if hi > lo:
            local_slice = drive_env[lo : hi + 1]
            peak_offset = int(np.argmax(local_slice))
            peak_f = lo + peak_offset
            # Chỉ snap nếu đỉnh cục bộ thực sự rõ ràng, và pha trộn 65% lưới chuẩn + 35% đỉnh thực tế
            if local_slice[peak_offset] > 0.15:
                snapped_t = 0.65 * bt + 0.35 * (peak_f / env_fps)
            else:
                snapped_t = bt
        else:
            snapped_t = bt
        snapped_beats.append(round(float(snapped_t), 4))

    return best_bpm, np.array(snapped_beats, dtype=np.float64)


def detect_downbeat_phase(
    beats: np.ndarray,
    features: Dict[str, np.ndarray],
    sr: int,
    hop_length: int = 512,
) -> int:
    """
    Xác định phách mạnh đầu ô nhịp 4/4 (Downbeat - Beat 1 of Bar).
    Trả về chỉ số offset `phase_idx` trong {0, 1, 2, 3} sao cho `beats[phase_idx::4]` là đầu mỗi Bar.
    Trong nhạc Deep House 4/4:
      - Đầu mỗi Bar (phách 1) và đầu mỗi cụm 4 Bars (16 beats) là nơi thay đổi hợp âm,
        nhấn Sub-Bass và có độ biến thiên năng lượng (novelty) lớn nhất.
    """
    if len(beats) < 8:
        return 0

    env_fps = float(sr) / float(hop_length)
    n_frames = len(features["rms_full"])
    beat_frames = np.clip(np.round(beats * env_fps).astype(int), 0, n_frames - 1)

    onset_bass = features["onset_bass"]
    rms_bass = features["rms_bass"]
    rms_mid = features["rms_mid"]

    # Độ biến thiên năng lượng giữa beat hiện tại và beat trước đó (harmonic/bass change)
    bass_At = rms_bass[beat_frames]
    mid_At = rms_mid[beat_frames]
    kick_At = onset_bass[beat_frames]

    bass_change = np.abs(np.diff(bass_At, prepend=bass_At[0]))
    mid_change = np.abs(np.diff(mid_At, prepend=mid_At[0]))

    best_phase = 0
    best_score = -1e18

    for p in range(4):
        idx = np.arange(p, len(beats), 4)
        if len(idx) == 0:
            continue
        # Điểm thưởng cho phách 1: Kick mạnh + thay đổi Bassline + thay đổi hợp âm Mid
        bar_score = (
            0.45 * float(np.mean(kick_At[idx]))
            + 0.35 * float(np.mean(bass_change[idx]))
            + 0.20 * float(np.mean(mid_change[idx]))
        )
        if bar_score > best_score:
            best_score = bar_score
            best_phase = p

    return best_phase


# ═════════════════════════════════════════════════════════════════════════════
# 4. DEEP HOUSE STRUCTURAL SEGMENTATION (Intro / Groove / Buildup / Drop / Breakdown / Outro)
# ═════════════════════════════════════════════════════════════════════════════

def build_bars_and_sections(
    beats: np.ndarray,
    downbeat_phase: int,
    features: Dict[str, np.ndarray],
    sr: int,
    duration_sec: float,
    hop_length: int = 512,
) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    """
    Xây dựng danh sách Beats chi tiết, danh sách Bars (ô nhịp 4/4) và phân đoạn cấu trúc nhạc
    (Sections: intro, groove, buildup, drop, breakdown, outro).
    """
    env_fps = float(sr) / float(hop_length)
    n_frames = len(features["rms_full"])

    rms_full = features["rms_full"]
    rms_bass = features["rms_bass"]
    rms_mid = features["rms_mid"]
    rms_high = features["rms_high"]
    onset_comb = features["onset_combined"]
    onset_bass = features["onset_bass"]

    # Chuẩn hóa các đường năng lượng về thang [0.0, 1.0] theo phân vị 98%
    def _norm(arr: np.ndarray) -> np.ndarray:
        p98 = float(np.percentile(arr, 98)) if len(arr) > 0 else 1.0
        return np.clip(arr / max(p98, 1e-8), 0.0, 1.0)

    norm_full = _norm(rms_full)
    norm_bass = _norm(rms_bass)
    norm_mid = _norm(rms_mid)
    norm_high = _norm(rms_high)

    # 1. Tạo danh sách Beats kèm thông tin phách (1, 2, 3, 4) và năng lượng
    beat_records: List[Dict] = []
    for i, bt in enumerate(beats):
        f_idx = int(np.clip(round(bt * env_fps), 0, n_frames - 1))
        beat_in_bar = ((i - downbeat_phase) % 4) + 1
        bar_idx = max(0, (i - downbeat_phase) // 4)
        beat_records.append({
            "beat_index": i,
            "time": round(float(bt), 4),
            "bar_index": int(bar_idx),
            "beat_in_bar": int(beat_in_bar),
            "is_downbeat": bool(beat_in_bar == 1),
            "energy": round(float(norm_full[f_idx]), 4),
            "kick_strength": round(float(onset_bass[f_idx]), 4),
        })

    # 2. Tạo danh sách Bars (ô nhịp 4 phách chuẩn 4/4)
    downbeat_indices = list(range(downbeat_phase, len(beats), 4))
    if not downbeat_indices:
        downbeat_indices = [0]

    bars: List[Dict] = []
    for b_idx, start_beat_i in enumerate(downbeat_indices):
        start_t = float(beats[start_beat_i])
        if b_idx + 1 < len(downbeat_indices):
            end_beat_i = downbeat_indices[b_idx + 1]
            end_t = float(beats[end_beat_i])
        else:
            # Ô nhịp cuối
            avg_bar_dur = (beats[min(len(beats) - 1, start_beat_i + 3)] - start_t) * (4.0 / 3.0) if len(beats) > start_beat_i + 3 else 2.0
            end_t = min(float(duration_sec), start_t + max(0.5, float(avg_bar_dur)))
            end_beat_i = len(beats)

        f_start = int(np.clip(round(start_t * env_fps), 0, n_frames - 1))
        f_end = int(np.clip(round(end_t * env_fps), f_start + 1, n_frames))

        bar_e_full = float(np.mean(norm_full[f_start:f_end]))
        bar_e_bass = float(np.mean(norm_bass[f_start:f_end]))
        bar_e_mid = float(np.mean(norm_mid[f_start:f_end]))
        bar_e_high = float(np.mean(norm_high[f_start:f_end]))
        bar_onset_density = float(np.mean(onset_comb[f_start:f_end]))

        bars.append({
            "bar_index": b_idx,
            "start": round(start_t, 4),
            "end": round(end_t, 4),
            "duration": round(end_t - start_t, 4),
            "start_beat": int(start_beat_i),
            "num_beats": int(end_beat_i - start_beat_i),
            "rms_energy": round(bar_e_full, 4),
            "bass_energy": round(bar_e_bass, 4),
            "mid_energy": round(bar_e_mid, 4),
            "high_energy": round(bar_e_high, 4),
            "onset_density": round(bar_onset_density, 4),
        })

    if not bars:
        return beat_records, [], []

    # 3. Phân đoạn cấu trúc bài nhạc theo Phrase 4 / 8 ô nhịp (Deep House Phrase Architecture)
    n_bars = len(bars)
    e_full_arr = np.array([b["rms_energy"] for b in bars], dtype=np.float32)
    e_bass_arr = np.array([b["bass_energy"] for b in bars], dtype=np.float32)
    e_high_arr = np.array([b["high_energy"] for b in bars], dtype=np.float32)

    # Làm mượt nhẹ trên cửa sổ 2 bars để tránh nhiễu cục bộ
    kernel = np.array([0.25, 0.5, 0.25], dtype=np.float32)
    e_smooth = np.convolve(np.pad(e_full_arr, (1, 1), mode="edge"), kernel, mode="valid")
    bass_smooth = np.convolve(np.pad(e_bass_arr, (1, 1), mode="edge"), kernel, mode="valid")
    high_smooth = np.convolve(np.pad(e_high_arr, (1, 1), mode="edge"), kernel, mode="valid")

    # Ngưỡng thích nghi theo phân phối năng lượng của chính bài nhạc
    q30 = float(np.percentile(e_smooth, 30))
    q55 = float(np.percentile(e_smooth, 55))
    q75 = float(np.percentile(e_smooth, 75))
    bass_q40 = float(np.percentile(bass_smooth, 40))
    bass_q70 = float(np.percentile(bass_smooth, 70))

    # Gom cụm theo đơn vị Phrase 4 bars (chuẩn Deep House 4 / 8 / 16 bars)
    phrase_size = 4 if n_bars >= 12 else 2
    phrase_labels: List[str] = []
    n_phrases = math.ceil(n_bars / phrase_size)

    for p_idx in range(n_phrases):
        b0 = p_idx * phrase_size
        b1 = min(n_bars, (p_idx + 1) * phrase_size)
        pos_ratio = ((b0 + b1) * 0.5) / max(1, n_bars)

        p_energy = float(np.mean(e_smooth[b0:b1]))
        p_bass = float(np.mean(bass_smooth[b0:b1]))
        p_high = float(np.mean(high_smooth[b0:b1]))

        # Độ dốc năng lượng trong phrase và so với phrase kế tiếp
        slope = float(e_smooth[b1 - 1] - e_smooth[b0]) if b1 - b0 > 1 else 0.0
        next_b1 = min(n_bars, b1 + phrase_size)
        next_energy = float(np.mean(e_smooth[b1:next_b1])) if b1 < n_bars else p_energy
        next_bass = float(np.mean(bass_smooth[b1:next_b1])) if b1 < n_bars else p_bass

        # Quy tắc phân loại cấu trúc Deep House:
        if p_idx == 0 or (pos_ratio < 0.14 and p_energy < q55):
            label = "intro"
        elif p_idx == n_phrases - 1 or (pos_ratio > 0.86 and p_energy < q55):
            label = "outro"
        elif p_energy >= q75 and p_bass >= bass_q70:
            label = "drop"
        elif (
            b1 < n_bars
            and next_energy >= q75
            and next_bass >= bass_q70
            and (slope > 0.04 or p_high > p_bass * 0.85 or p_energy < next_energy)
        ):
            label = "buildup"
        elif p_energy <= q30 or p_bass <= bass_q40:
            label = "breakdown" if pos_ratio > 0.15 else "intro"
        else:
            label = "groove"

        phrase_labels.append(label)

    # Đảm bảo tính hợp lý của cấu trúc âm nhạc:
    # Nếu bài nhạc đủ dài (>= 16 bars) mà chưa có 'drop', gán phrase có năng lượng (energy + bass) cao nhất giữa bài thành 'drop'
    if n_phrases >= 4 and "drop" not in phrase_labels:
        mid_candidates = range(1, max(2, n_phrases - 1))
        best_p = max(
            mid_candidates,
            key=lambda p: float(
                np.mean(e_smooth[p * phrase_size : min(n_bars, (p + 1) * phrase_size)])
                + np.mean(bass_smooth[p * phrase_size : min(n_bars, (p + 1) * phrase_size)])
            ),
        )
        phrase_labels[best_p] = "drop"
        if best_p >= 2 and phrase_labels[best_p - 1] not in ("intro", "drop"):
            phrase_labels[best_p - 1] = "buildup"

    # Ánh xạ nhãn phrase vào từng Bar
    for p_idx, label in enumerate(phrase_labels):
        b0 = p_idx * phrase_size
        b1 = min(n_bars, (p_idx + 1) * phrase_size)
        for bi in range(b0, b1):
            bars[bi]["section"] = label

    # Gộp các Bars liên tiếp cùng nhãn thành danh sách Sections
    SECTION_NAMES_VI = {
        "intro": "Intro (Mở đầu)",
        "groove": "Deep Groove (Nhịp chính)",
        "buildup": "Build-up (Dồn nhịp)",
        "drop": "Drop / Climax (Cao trào)",
        "breakdown": "Breakdown (Lắng nhịp)",
        "outro": "Outro (Kết bài)",
    }

    sections: List[Dict] = []
    cur_sec_type = bars[0]["section"]
    cur_start_bar = 0

    for bi in range(1, n_bars + 1):
        sec_type = bars[bi]["section"] if bi < n_bars else None
        if sec_type != cur_sec_type:
            sec_bars = bars[cur_start_bar:bi]
            s_time = sec_bars[0]["start"]
            e_time = sec_bars[-1]["end"]
            avg_e = float(np.mean([b["rms_energy"] for b in sec_bars]))
            avg_b = float(np.mean([b["bass_energy"] for b in sec_bars]))
            sections.append({
                "section_index": len(sections),
                "type": cur_sec_type,
                "label": SECTION_NAMES_VI.get(cur_sec_type, cur_sec_type.title()),
                "start_bar": int(cur_start_bar),
                "end_bar": int(bi - 1),
                "num_bars": int(bi - cur_start_bar),
                "start": round(float(s_time), 4),
                "end": round(float(e_time), 4),
                "duration": round(float(e_time - s_time), 4),
                "avg_energy": round(avg_e, 4),
                "avg_bass": round(avg_b, 4),
            })
            if bi < n_bars:
                cur_sec_type = sec_type
                cur_start_bar = bi

    # Nếu có đoạn đầu tiên trước bar 0 (pre-roll > 0.25s), nối vào đầu section 0
    if sections and bars[0]["start"] > 0.05:
        sections[0]["start"] = 0.0
        sections[0]["duration"] = round(sections[0]["end"] - 0.0, 4)

    return beat_records, bars, sections


def detect_strong_onsets(
    features: Dict[str, np.ndarray],
    sr: int,
    hop_length: int = 512,
    min_spacing_sec: float = 0.22,
) -> List[Dict]:
    """Trích xuất các đỉnh Onset mạnh (tiếng trống/accent/crash) phục vụ cắt syncopation."""
    env_fps = float(sr) / float(hop_length)
    onset = features["onset_combined"]
    min_dist = max(1, int(round(min_spacing_sec * env_fps)))
    peaks, props = signal.find_peaks(onset, height=0.35, distance=min_dist, prominence=0.12)

    results: List[Dict] = []
    for p in peaks:
        t = float(p) / env_fps
        results.append({
            "time": round(t, 4),
            "strength": round(float(onset[p]), 4),
        })
    return results


# ═════════════════════════════════════════════════════════════════════════════
# 4B. RELAX / CLASSICAL / SOUND-WAVE (SÓNG ÂM) ACOUSTIC ENGINE
# ═════════════════════════════════════════════════════════════════════════════

def analyze_relax_wave_track(
    audio_path: str,
    max_duration: Optional[float] = None,
    sr: int = 22050,
    hop_length: int = 512,
    start_offset: float = 0.0,
    genre_profile: str = "relax_wave",
) -> Dict:
    """
    Phân tích chuyên biệt cho nhạc Relax (Sóng âm / Sound Waves, Classical, Piano, Ambient, Healing):
      - Không ép lưới trống Kick 4/4 cố định của EDM.
      - Phân tích 3 dải tần giai điệu:
          * Warm Cello / Pad / Sub-Wave (40 - 250 Hz)
          * Melodic Core: Piano / Violin / Acoustic (250 - 3200 Hz, trọng số 65%)
          * Harmonic Shimmer / Air / Singing Bowl (3200 - 9000 Hz)
      - Trích xuất:
          * `wave_valleys` (Đáy sóng âm / Điểm lấy hơi giữa 2 câu nhạc — điểm chuyển cảnh êm nhất)
          * `melodic_onsets` (Đỉnh hợp âm / Nốt mở đầu câu nhạc Classical/Piano)
          * `wave_crests` (Đỉnh dâng trào cảm xúc của con sóng âm)
          * `bars` & `sections` tương thích 100% với cấu trúc dữ liệu của `plan_cuts.py`.
    """
    y, actual_sr = load_audio_segment(
        audio_path, target_sr=sr, start_offset=start_offset, max_duration=max_duration
    )
    duration_sec = round(float(len(y)) / float(actual_sr), 4)
    env_fps = float(actual_sr) / float(hop_length)
    frame_length = hop_length * 4

    # 1. Tách 3 băng tần đặc trưng của nhạc Classical / Ambient / Sóng âm
    y_warm = _butter_bandpass(y, actual_sr, 40.0, 250.0, order=4)
    y_melody = _butter_bandpass(y, actual_sr, 250.0, 3200.0, order=4)
    y_air = _butter_bandpass(y, actual_sr, 3200.0, 9000.0, order=4)

    rms_full = _frame_rms(y, frame_length, hop_length)
    rms_warm = _frame_rms(y_warm, frame_length, hop_length)
    rms_melody = _frame_rms(y_melody, frame_length, hop_length)
    rms_air = _frame_rms(y_air, frame_length, hop_length)

    def _norm(arr: np.ndarray) -> np.ndarray:
        p98 = float(np.percentile(arr, 98)) if len(arr) > 0 else 1.0
        return np.clip(arr / max(p98, 1e-8), 0.0, 1.0)

    norm_full = _norm(rms_full)
    norm_warm = _norm(rms_warm)
    norm_melody = _norm(rms_melody)
    norm_air = _norm(rms_air)

    onset_melody = _onset_envelope(rms_melody, smooth_win=4)
    onset_warm = _onset_envelope(rms_warm, smooth_win=5)
    onset_air = _onset_envelope(rms_air, smooth_win=4)
    onset_relax = (0.65 * onset_melody + 0.20 * onset_warm + 0.15 * onset_air).astype(np.float32)

    # 2. Đường bao Sóng Âm mượt (cửa sổ ~1.8 giây) để bắt chu kỳ Sóng dâng (Swell) & Đáy sóng (Valley)
    win_frames = max(5, int(round(1.8 * env_fps)))
    if win_frames % 2 == 0:
        win_frames += 1
    hann = np.hanning(win_frames).astype(np.float32)
    hann /= max(float(hann.sum()), 1e-8)
    wave_env = np.convolve(
        np.pad(0.55 * norm_melody + 0.30 * norm_warm + 0.15 * norm_air, (win_frames // 2, win_frames // 2), mode="edge"),
        hann,
        mode="valid",
    )[: len(norm_full)]

    # 3. Phát hiện Đáy sóng âm (Wave Valleys / Breath Pauses) & Đỉnh sóng âm (Wave Crests)
    min_valley_dist = max(1, int(round(3.5 * env_fps)))
    valley_idx, _ = signal.find_peaks(-wave_env, distance=min_valley_dist, prominence=0.025)
    crest_idx, _ = signal.find_peaks(wave_env, distance=min_valley_dist, prominence=0.03)

    wave_valleys = [
        {"time": round(float(idx) / env_fps, 4), "energy": round(float(wave_env[idx]), 4)}
        for idx in valley_idx
    ]
    wave_crests = [
        {"time": round(float(idx) / env_fps, 4), "energy": round(float(wave_env[idx]), 4)}
        for idx in crest_idx
    ]

    # 4. Phát hiện Điểm nhấn câu nhạc (Melodic Phrase Onsets: nốt Piano/Strings/Hợp âm đầu câu)
    min_mel_dist = max(1, int(round(0.45 * env_fps)))
    mel_peaks, _ = signal.find_peaks(onset_relax, height=0.22, distance=min_mel_dist, prominence=0.08)
    melodic_onsets = [
        {"time": round(float(p) / env_fps, 4), "strength": round(float(onset_relax[p]), 4)}
        for p in mel_peaks
    ]

    # 5. Ước lượng nhịp thở tương đương (Effective Slow Tempo: 60 - 92 BPM) để tạo lưới Phrase/Bar mềm
    bpm, raw_beats = estimate_bpm_and_beats(
        onset_relax,
        onset_warm,
        sr=actual_sr,
        hop_length=hop_length,
        bpm_min=60.0,
        bpm_max=96.0,
    )
    # Snap nhẹ các mốc đầu ô nhịp vào điểm nhấn giai điệu hoặc đáy sóng gần nhất (±0.35s)
    features_compat = {
        "rms_full": rms_full,
        "rms_bass": rms_warm,
        "rms_mid": rms_melody,
        "rms_high": rms_air,
        "onset_bass": onset_warm,
        "onset_mid": onset_melody,
        "onset_high": onset_air,
        "onset_combined": onset_relax,
    }
    downbeat_phase = detect_downbeat_phase(raw_beats, features_compat, sr=actual_sr, hop_length=hop_length)
    beat_records, bars, sections = build_bars_and_sections(
        beats=raw_beats,
        downbeat_phase=downbeat_phase,
        features=features_compat,
        sr=actual_sr,
        duration_sec=duration_sec,
        hop_length=hop_length,
    )

    # Chuẩn hoá lại nhãn Section theo ngôn ngữ cảm xúc của nhạc Relax / Classical / Sóng âm
    RELAX_SECTION_LABELS = {
        "intro": "Intro (Khởi âm / Mở đầu êm)",
        "breakdown": "Calm Wave (Sóng êm / Lắng đọng)",
        "groove": "Melody Flow (Dòng giai điệu chính)",
        "buildup": "Crescendo (Sóng dâng cảm xúc)",
        "drop": "Emotional Peak (Cao trào hoà âm)",
        "outro": "Outro (Dư âm / Kết lắng)",
    }
    for sec in sections:
        sec["label"] = RELAX_SECTION_LABELS.get(sec["type"], sec["label"])

    return {
        "audio_file": os.path.abspath(audio_path),
        "audio_name": Path(audio_path).name,
        "start_offset": round(float(start_offset or 0.0), 4),
        "genre_profile": genre_profile,
        "time_signature": "4/4 (Rubato / Wave Flow)",
        "sample_rate": actual_sr,
        "duration": duration_sec,
        "bpm": bpm,
        "beat_period_sec": round(60.0 / bpm, 4),
        "bar_duration_sec": round(240.0 / bpm, 4),
        "downbeat_phase": int(downbeat_phase),
        "total_beats": len(beat_records),
        "total_bars": len(bars),
        "total_sections": len(sections),
        "sections": sections,
        "bars": bars,
        "beats": beat_records,
        "onset_peaks": melodic_onsets,
        "wave_valleys": wave_valleys,
        "wave_crests": wave_crests,
    }


# ═════════════════════════════════════════════════════════════════════════════
# 5. MAIN ANALYSIS ENTRYPOINT & CLI
# ═════════════════════════════════════════════════════════════════════════════

def analyze_deep_house_track(
    audio_path: str,
    max_duration: Optional[float] = None,
    bpm_min: float = 100.0,
    bpm_max: float = 135.0,
    fixed_bpm: Optional[float] = None,
    sr: int = 22050,
    hop_length: int = 512,
    start_offset: float = 0.0,
    genre_profile: str = "deep_house",
) -> Dict:
    """Chạy toàn bộ pipeline phân tích nhạc (Deep House hoặc Relax/Classical/Sóng âm) và trả về dictionary JSON.

    `start_offset`: bắt đầu phân tích từ giây thứ N của file (clip nhạc bị trim đầu trên timeline).
    Mọi mốc thời gian trả về đều tính tương đối từ `start_offset`.
    """
    if (genre_profile or "deep_house").lower() in (
        "relax",
        "relax_wave",
        "wave_relax",
        "classical_relax",
        "classical",
        "ambient",
        "wave",
    ):
        try:
            from media_cache import get_cached_music_analysis, put_cached_music_analysis
            cached_rw = get_cached_music_analysis(
                audio_path=audio_path,
                genre_profile=genre_profile,
                fixed_bpm=fixed_bpm,
                start_offset=start_offset,
                max_duration=max_duration,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
            )
            if cached_rw is not None:
                return cached_rw
        except Exception:
            pass
        rw_res = analyze_relax_wave_track(
            audio_path=audio_path,
            max_duration=max_duration,
            sr=sr,
            hop_length=hop_length,
            start_offset=start_offset,
            genre_profile=genre_profile,
        )
        try:
            from media_cache import put_cached_music_analysis
            put_cached_music_analysis(
                audio_path=audio_path,
                analysis_data=rw_res,
                genre_profile=genre_profile,
                fixed_bpm=fixed_bpm,
                start_offset=start_offset,
                max_duration=max_duration,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
            )
        except Exception:
            pass
        return rw_res

    try:
        from media_cache import get_cached_music_analysis
        cached_dh = get_cached_music_analysis(
            audio_path=audio_path,
            genre_profile=genre_profile,
            fixed_bpm=fixed_bpm,
            start_offset=start_offset,
            max_duration=max_duration,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
        )
        if cached_dh is not None:
            return cached_dh
    except Exception:
        pass

    y, actual_sr = load_audio_segment(
        audio_path, target_sr=sr, start_offset=start_offset, max_duration=max_duration
    )
    duration_sec = round(float(len(y)) / float(actual_sr), 4)

    features = compute_multiband_features(y, actual_sr, hop_length=hop_length)
    bpm, beats = estimate_bpm_and_beats(
        features["onset_combined"],
        features["onset_bass"],
        sr=actual_sr,
        hop_length=hop_length,
        bpm_min=bpm_min,
        bpm_max=bpm_max,
        fixed_bpm=fixed_bpm,
    )
    downbeat_phase = detect_downbeat_phase(beats, features, sr=actual_sr, hop_length=hop_length)
    beat_records, bars, sections = build_bars_and_sections(
        beats=beats,
        downbeat_phase=downbeat_phase,
        features=features,
        sr=actual_sr,
        duration_sec=duration_sec,
        hop_length=hop_length,
    )
    onset_peaks = detect_strong_onsets(features, sr=actual_sr, hop_length=hop_length)

    dh_res = {
        "audio_file": os.path.abspath(audio_path),
        "audio_name": Path(audio_path).name,
        "start_offset": round(float(start_offset or 0.0), 4),
        "genre_profile": "deep_house",
        "time_signature": "4/4",
        "sample_rate": actual_sr,
        "duration": duration_sec,
        "bpm": bpm,
        "beat_period_sec": round(60.0 / bpm, 4),
        "bar_duration_sec": round(240.0 / bpm, 4),
        "downbeat_phase": int(downbeat_phase),
        "total_beats": len(beat_records),
        "total_bars": len(bars),
        "total_sections": len(sections),
        "sections": sections,
        "bars": bars,
        "beats": beat_records,
        "onset_peaks": onset_peaks,
    }
    try:
        from media_cache import put_cached_music_analysis
        put_cached_music_analysis(
            audio_path=audio_path,
            analysis_data=dh_res,
            genre_profile=genre_profile,
            fixed_bpm=fixed_bpm,
            start_offset=start_offset,
            max_duration=max_duration,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
        )
    except Exception:
        pass
    return dh_res


def print_analysis_summary(data: Dict) -> None:
    """In bảng tóm tắt trực quan kết quả phân tích nhạc Deep House ra console."""
    print("=" * 76)
    print(f"  PHÂN TÍCH NHẠC DEEP HOUSE — {data['audio_name']}")
    print("=" * 76)
    print(f"  File nhạc       : {data['audio_file']}")
    print(f"  Thời lượng      : {data['duration']:.2f}s ({data['duration']/60.0:.2f} phút)")
    print(f"  Tempo (BPM)     : {data['bpm']:.2f} BPM  |  Nhịp: {data['time_signature']}")
    print(f"  Chu kỳ 1 Beat   : {data['beat_period_sec']:.3f}s  |  1 Bar (4 Beats): {data['bar_duration_sec']:.3f}s")
    print(f"  Tổng số Beats   : {data['total_beats']} beats  |  Tổng số Ô nhịp (Bars): {data['total_bars']} bars")
    print("-" * 76)
    print(f"  {'#':<3} {'Đoạn nhạc (Section)':<28} {'Từ Bar -> Bar':<15} {'Thời gian (s)':<18} {'Năng lượng':<10}")
    print("-" * 76)
    for sec in data["sections"]:
        bar_range = f"Bar {sec['start_bar']:>3} -> {sec['end_bar']:>3} ({sec['num_bars']:>2}b)"
        time_range = f"{sec['start']:>6.2f}s - {sec['end']:>6.2f}s"
        e_bar = "█" * max(1, int(round(sec["avg_energy"] * 10)))
        print(f"  {sec['section_index']+1:<3} {sec['label']:<28} {bar_range:<15} {time_range:<18} {sec['avg_energy']:.2f} {e_bar}")
    print("=" * 76)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Phân tích nhạc Deep House lấy Beat, Ô nhịp (Bar 4/4) và Đoạn nhạc (Section)."
    )
    parser.add_argument("--audio", "-a", required=True, help="Đường dẫn tới file nhạc (.mp3, .wav, .flac, .mp4)")
    parser.add_argument("--output", "-o", default="music_analysis.json", help="Đường dẫn file JSON xuất ra")
    parser.add_argument("--max-duration", "-d", type=float, default=None, help="Giới hạn thời lượng phân tích (giây)")
    parser.add_argument("--bpm-min", type=float, default=100.0, help="BPM tối thiểu (mặc định: 100)")
    parser.add_argument("--bpm-max", type=float, default=135.0, help="BPM tối đa (mặc định: 135)")
    parser.add_argument("--fixed-bpm", type=float, default=None, help="Cố định BPM nếu đã biết trước")
    parser.add_argument("--offset", type=float, default=0.0, help="Bắt đầu phân tích từ giây thứ N của file")
    args = parser.parse_args()

    result = analyze_deep_house_track(
        audio_path=args.audio,
        max_duration=args.max_duration,
        bpm_min=args.bpm_min,
        bpm_max=args.bpm_max,
        fixed_bpm=args.fixed_bpm,
        start_offset=args.offset,
    )
    print_analysis_summary(result)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    print(f"[OK] Đã lưu kết quả phân tích nhạc tại: {out_path.resolve()}")


if __name__ == "__main__":
    main()
