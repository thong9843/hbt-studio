"""Lõi xử lý & trộn âm thanh dùng chung cho toàn studio (BGM, SFX, clean TTS, -14 LUFS).

Cô lập hoàn toàn khỏi `core/`, `postv/`, `stickv/`, `chatting/` và `viralls/`.
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import subprocess
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.ffmpeg_utils import (
    ACROSSFADE_DURATION_S,
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    build_acrossfade_filter_graph,
    ffmpeg_exe,
    media_duration,
    run_ffmpeg_low_prio,
)

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}
MASTER_SR = 48000
MASTER_CH = 2
TARGET_LUFS = -14.0
TARGET_TP = -1.5
BGM_PRENORM_LUFS = -27.0
BGM_PRENORM_TP = -4.0

TOPIC_MOOD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "history": ("drama", "kịch tính", "căng thẳng", "tâm trạng", "slow", "confession"),
    "fun": ("quirky", "hài hước", "vui nhộn", "comic", "dí dỏm", "wacky", "nhí nhảnh", "nhanh"),
    "science": ("chill", "lofi", "tích cực", "tươi sáng", "nhẹ nhàng", "thư giãn", "positive"),
    "mystery": ("sneaky", "lén lút", "drama", "kịch tính", "căng thẳng", "mystery"),
}

SFX_KEYWORDS: dict[str, tuple[str, ...]] = {
    "whoosh": ("swoosh", "whoosh", "swipe", "transition", "fast-swoosh", "wind"),
    "pop": ("pop", "bubble", "click", "ding", "snap"),
    "impact": ("hit", "boom", "punch", "thud", "slam", "riser", "bass", "drop", "sting", "reveal"),
}


def read_wav_stereo_float32(path: Path) -> np.ndarray:
    """Đọc file WAV PCM 16-bit/32-bit thành mảng stereo float32 chuẩn hóa `[-1, 1]`."""
    with wave.open(str(path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    if n_frames == 0:
        return np.zeros((0, 2), dtype=np.float32)
    if sw == 2:
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    if ch <= 1:
        mono = data.reshape(-1, 1)
        return np.repeat(mono, 2, axis=1)
    return data.reshape(-1, ch)[:, :2]


def write_stereo_wav_atomic(path: Path, samples: np.ndarray, *, sr: int = MASTER_SR) -> Path:
    """Ghi mảng stereo float32 ra WAV PCM 16-bit an toàn qua file tạm."""
    path.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples, -0.99, 0.99)
    pcm = (clipped * 32767.0).astype(np.int16)
    tmp = path.with_name(f"{path.name}.tmp.wav")
    try:
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def measure_loudness_lufs(media_path: Path, *, timeout: float = 30.0) -> dict[str, float] | None:
    """Đo loudness EBU R128 (`input_i`, `input_tp`, `input_lra`, `input_thresh`) qua FFmpeg."""
    if not media_path.is_file():
        return None
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-nostats",
        *FFMPEG_RESOURCE_CLAMP,
        "-i",
        str(media_path),
        "-vn",
        "-af",
        "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]
    try:
        pr = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", pr.stderr or "", flags=re.DOTALL)
        if not m:
            return None
        data = json.loads(m.group(0))
        return {
            "input_i": float(data["input_i"]),
            "input_tp": float(data["input_tp"]),
            "input_lra": float(data["input_lra"]),
            "input_thresh": float(data["input_thresh"]),
            "target_offset": float(data.get("target_offset", 0.0)),
        }
    except Exception:
        return None


def clean_tts_wav(
    wav_path: Path,
    out_path: Path | None = None,
    *,
    pre_roll_ms: int = 40,
    post_roll_ms: int = 190,
    ghost_max_ms: int = 80,
    ghost_gap_ms: int = 220,
    fade_in_ms: int = 18,
    fade_out_ms: int = 20,
    rms_thresh: float = 0.010,
    use_zcr_gate: bool = False,
) -> dict[str, Any]:
    """Cắt lặng đầu/cuối thừa, khử tiếng ma đuôi và áp cosine fade chống click."""
    src = Path(wav_path)
    dest = Path(out_path) if out_path is not None else src
    empty = {
        "file_path": str(dest),
        "cleaned": False,
        "ghosts_removed": 0,
        "original_ms": 0.0,
        "cleaned_ms": 0.0,
    }
    if not src.is_file() or src.stat().st_size <= 44:
        return empty
    try:
        with wave.open(str(src), "rb") as wf:
            sr, ch, sw = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError):
        return empty

    if not raw or sw != 2 or sr <= 0:
        return empty

    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    mono = arr.reshape(-1, ch).mean(axis=1) if ch > 1 else arr
    n_samples = len(mono)
    win = max(1, int(sr * 0.010))
    n_wins = n_samples // win
    if n_wins < 4:
        return empty

    rms = np.sqrt(np.mean(mono[: n_wins * win].reshape(n_wins, win) ** 2, axis=1))
    if use_zcr_gate:
        peak_rms = float(np.max(rms)) if len(rms) else 0.0
        eff_thresh = max(float(rms_thresh), peak_rms * 0.06)
        zcr_floor = max(0.005, eff_thresh * 0.45)
        frames_2d = mono[: n_wins * win].reshape(n_wins, win)
        zcr = np.mean(np.abs(np.diff(np.signbit(frames_2d).astype(np.int8), axis=1)), axis=1)
        active = (rms >= eff_thresh) | ((rms >= zcr_floor) & (zcr >= 0.12))
    else:
        active = rms >= rms_thresh
    if not np.any(active):
        return empty

    ghosts_removed = 0
    # Cắt đảo âm ngắn rời rạc ở đuôi (tiếng ma sau khoảng lặng dài)
    max_ghost_wins = max(1, ghost_max_ms // 10)
    min_gap_wins = max(1, ghost_gap_ms // 10)
    idx = n_wins - 1
    while idx >= 0:
        if not active[idx]:
            idx -= 1
            continue
        seg_end = idx
        while idx >= 0 and active[idx]:
            idx -= 1
        seg_start = idx + 1
        if (seg_end - seg_start + 1) <= max_ghost_wins and seg_start >= min_gap_wins:
            if not np.any(active[seg_start - min_gap_wins : seg_start]):
                active[seg_start : seg_end + 1] = False
                ghosts_removed += 1
                continue
        break

    active_idx = np.flatnonzero(active)
    if len(active_idx) == 0:
        return empty

    s_idx = max(0, int(active_idx[0]) * win - int(sr * pre_roll_ms / 1000))
    e_idx = min(n_samples, (int(active_idx[-1]) + 1) * win + int(sr * post_roll_ms / 1000))
    if e_idx <= s_idx:
        return empty

    sliced = arr.reshape(-1, ch)[s_idx:e_idx].copy() if ch > 1 else arr[s_idx:e_idx].copy()
    fi = min(len(sliced) // 3, int(sr * fade_in_ms / 1000))
    fo = min(len(sliced) // 3, int(sr * fade_out_ms / 1000))
    if fi > 1:
        ramp_in = 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, fi, dtype=np.float32)))
        if ch > 1:
            sliced[:fi] *= ramp_in[:, None]
        else:
            sliced[:fi] *= ramp_in
    if fo > 1:
        ramp_out = 0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, fo, dtype=np.float32)))
        if ch > 1:
            sliced[-fo:] *= ramp_out[:, None]
        else:
            sliced[-fo:] *= ramp_out

    pcm = np.clip(sliced * 32767.0, -32768.0, 32767.0).astype(np.int16)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.tmp.wav")
    try:
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)

    return {
        "file_path": str(dest),
        "cleaned": True,
        "ghosts_removed": ghosts_removed,
        "original_ms": round(n_samples * 1000.0 / sr, 1),
        "cleaned_ms": round(len(sliced) * 1000.0 / sr, 1),
    }


def prepare_sfx_clip(
    sfx_src: Path,
    out_wav: Path,
    *,
    max_dur_s: float = 0.75,
    sample_rate: int = MASTER_SR,
) -> Path:
    """Chuyển SFX sang WAV 48kHz stereo sạch (cắt độ dài, chống click) với FFmpeg clamped."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.15, float(max_dur_s))
    fade_st = max(0.05, dur - 0.12)
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-i",
            str(sfx_src),
            "-vn",
            "-t",
            f"{dur:.3f}",
            "-af",
            (
                f"aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"afade=t=in:st=0:d=0.02,afade=t=out:st={fade_st:.3f}:d=0.12"
            ),
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        timeout=30.0,
    )
    return out_wav


def find_energetic_bgm_start(
    track_path: Path,
    target_dur_s: float,
    *,
    min_window_dbfs: float = -24.0,
    scan_limit_s: float = 45.0,
) -> float:
    """Tìm mốc giây sớm nhất mà cửa sổ 2s đầu tiên của BGM đạt `>= min_window_dbfs`."""
    try:
        dur = float(media_duration(track_path) or 0.0)
    except Exception:
        dur = 0.0
    max_scan = min(scan_limit_s, max(0.0, dur - 4.0)) if dur > 6.0 else scan_limit_s
    if max_scan <= 0.5:
        return 0.0

    sr = 16000
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        *FFMPEG_RESOURCE_CLAMP,
        "-t",
        f"{max_scan + 2.5:.2f}",
        "-i",
        str(track_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sr),
        "-f",
        "f32le",
        "-",
    ]
    try:
        pr = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        if pr.returncode != 0 or len(pr.stdout) < sr * 4 * 2:
            return 0.0
        pcm = np.frombuffer(pr.stdout, dtype=np.float32)
    except Exception:
        return 0.0

    win = sr * 2
    step = sr // 2
    if len(pcm) <= win:
        return 0.0

    best_idx = 0
    best_db = -120.0
    # Ưu tiên giữ phần đuôi đủ dài nếu bài đủ dài, nhưng luôn ưu tiên vào thẳng nhịp có năng lượng
    max_offset_samples = len(pcm) - win
    if dur > target_dur_s + 4.0:
        tail_guard = max(6.0, min(target_dur_s, 20.0))
        max_offset_samples = min(max_offset_samples, int((dur - tail_guard) * sr))

    for pos in range(0, max(1, max_offset_samples + 1), step):
        seg = pcm[pos : pos + win]
        rms = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0
        db = 20.0 * math.log10(max(1e-7, rms))
        if db >= min_window_dbfs:
            return round(pos / float(sr), 2)
        if db > best_db:
            best_db = db
            best_idx = pos
    return round(best_idx / float(sr), 2)


def render_smart_bgm_wav(
    playlist: Sequence[Path],
    target_duration_s: float,
    out_wav: Path,
    *,
    start_sec: float | None = None,
    crossfade_s: float = 2.0,
    sample_rate: int = MASTER_SR,
    bgm_lufs: float = BGM_PRENORM_LUFS,
    bgm_tp: float = BGM_PRENORM_TP,
) -> Path | None:
    """Nối nhạc nền và ĐỌC THẬT từ `start_sec` (`-ss`) + pre-norm `-27 LUFS` @ 48kHz."""
    tracks = [Path(p) for p in playlist if Path(p).is_file()]
    if not tracks:
        return None
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    dur_target = max(0.5, float(target_duration_s))

    eff_start = (
        max(0.0, float(start_sec))
        if start_sec is not None
        else find_energetic_bgm_start(tracks[0], dur_target)
    )

    try:
        d0 = float(media_duration(tracks[0]) or 0.0)
    except Exception:
        d0 = 0.0
    if d0 > 0.0 and eff_start >= max(0.0, d0 - 2.5):
        eff_start = 0.0

    if len(tracks) == 1:
        avail_first = max(2.0, (d0 - eff_start) if d0 > eff_start else 12.0)
        if avail_first < dur_target + 2.0:
            repeats = max(2, int((dur_target + 4.0) / max(avail_first - crossfade_s, 2.0)) + 1)
            tracks = [tracks[0]] * min(repeats, 12)

    inputs: list[str | Path] = []
    for idx, track in enumerate(tracks):
        if idx == 0 and eff_start > 0.05:
            inputs.extend(["-ss", f"{eff_start:.3f}"])
        elif eff_start > 0.05 and track == tracks[0] and d0 - eff_start >= 8.0:
            inputs.extend(["-ss", f"{eff_start:.3f}"])
        inputs.extend(["-i", track])

    fc, out_label = build_acrossfade_filter_graph(
        len(tracks),
        dur_target,
        crossfade_s=crossfade_s,
    )
    fade_out_st = max(0.2, dur_target - 1.2)
    fc_norm = (
        f"{fc};{out_label}"
        f"afade=t=in:st=0:d=0.15,"
        f"afade=t=out:st={fade_out_st:.3f}:d=1.2,"
        f"loudnorm=I={bgm_lufs:.1f}:TP={bgm_tp:.1f}:LRA=11[bgm_norm]"
    )
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            *inputs,
            "-filter_complex",
            fc_norm,
            "-map",
            "[bgm_norm]",
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        timeout=60.0,
    )
    return out_wav if out_wav.is_file() else None


def mix_bgm_with_delta_db(
    voice_buf: np.ndarray,
    bgm_raw: np.ndarray,
    active_voice_mask: np.ndarray,
    *,
    target_delta_db: float = -14.0,
    min_delta_db: float = -16.0,
    max_delta_db: float = -12.0,
    swell_delta_db: float = -8.0,
    voice_regions: Sequence[tuple[int, int]] = (),
    pause_regions: Sequence[tuple[int, int]] = (),
    sfx_evidence_regions: Sequence[tuple[int, int]] = (),
    silence_drop_regions: Sequence[tuple[int, int]] = (),
    sr: int = MASTER_SR,
) -> tuple[np.ndarray, float | None]:
    """Trộn đường bao BGM theo ngưỡng `bgm_to_voice_delta_db ∈ [-16, -12] dB` đo trên vùng thoại."""
    n = len(voice_buf)
    if n == 0 or len(bgm_raw) == 0:
        return np.zeros((n, 2), dtype=np.float32), None

    work = np.zeros((n, 2), dtype=np.float32)
    take = min(n, len(bgm_raw))
    work[:take] = bgm_raw[:take]

    has_vo = bool(np.any(active_voice_mask))
    if not has_vo:
        return work * np.float32(0.45), None

    vo_samples = voice_buf[active_voice_mask]
    voice_rms = float(np.sqrt(np.mean(vo_samples * vo_samples))) if len(vo_samples) else 0.0
    if voice_rms <= 0.002:
        return work * np.float32(0.45), None

    # Nghỉ/đuôi cho BGM nổi lên [-9, -7] dB dưới giọng; lúc có giọng giữ đúng target_delta_db
    swell_ratio = 10.0 ** ((swell_delta_db - target_delta_db) / 20.0)
    sfx_ev_ratio = 10.0 ** ((-22.0 - target_delta_db) / 20.0)
    pause_ratio = 10.0 ** ((-26.0 - target_delta_db) / 20.0)

    env = np.full(n, swell_ratio, dtype=np.float32)
    if voice_regions:
        for s0, e0 in voice_regions:
            s_c, e_c = max(0, s0), min(n, e0)
            if e_c > s_c:
                env[s_c:e_c] = np.minimum(env[s_c:e_c], 1.0)
    else:
        env[active_voice_mask] = 1.0

    for s0, e0 in sfx_evidence_regions:
        s_c, e_c = max(0, s0), min(n, e0)
        if e_c > s_c:
            env[s_c:e_c] = np.minimum(env[s_c:e_c], sfx_ev_ratio)

    for s0, e0 in pause_regions:
        s_c, e_c = max(0, s0), min(n, e0)
        if e_c > s_c:
            env[s_c:e_c] = np.minimum(env[s_c:e_c], pause_ratio)

    for s0, e0 in silence_drop_regions:
        s_c, e_c = max(0, s0), min(n, e0)
        if e_c > s_c:
            env[s_c:e_c] = np.minimum(env[s_c:e_c], 0.04)

    win = max(1, int(round(0.04 * sr)))
    if n > win:
        kernel = np.ones(win, dtype=np.float32) / float(win)
        env = np.convolve(env, kernel, mode="same")

    shaped = work * env[:, None]
    bgm_on_vo = shaped[active_voice_mask]
    bgm_vo_rms = float(np.sqrt(np.mean(bgm_on_vo * bgm_on_vo))) if len(bgm_on_vo) else 0.0
    if bgm_vo_rms <= 1e-6:
        return shaped, None

    # Khóa cứng tỷ lệ BGM/Voice trên chính tập active_voice_mask về đúng target_delta_db
    clamped_target = max(min_delta_db + 0.2, min(max_delta_db - 0.2, float(target_delta_db)))
    desired_bgm_rms = voice_rms * (10.0 ** (clamped_target / 20.0))
    gain_corr = max(0.1, min(18.0, desired_bgm_rms / bgm_vo_rms))
    final_bgm = shaped * np.float32(gain_corr)

    final_on_vo = final_bgm[active_voice_mask]
    final_vo_rms = float(np.sqrt(np.mean(final_on_vo * final_on_vo))) if len(final_on_vo) else 0.0
    delta_db = round(20.0 * math.log10(max(1e-7, final_vo_rms) / voice_rms), 2)
    return final_bgm, delta_db


def master_loudnorm_48k(
    raw_mix_wav: Path,
    out_master_wav: Path,
    *,
    total_dur: float,
    target_lufs: float = TARGET_LUFS,
    target_tp: float = TARGET_TP,
    sr: int = MASTER_SR,
) -> float | None:
    """Chuẩn hóa hỗn hợp cuối bằng loudnorm 2-pass về `-14.0 LUFS` (`TP <= -1.0`) @ 48kHz stereo."""
    stats = measure_loudness_lufs(raw_mix_wav)
    if stats is not None and -60.0 < stats.get("input_i", -99.0) < 0.0:
        ln_filter = (
            f"loudnorm=I={target_lufs:.1f}:TP={target_tp:.1f}:LRA=11:"
            f"measured_I={stats['input_i']:.2f}:"
            f"measured_TP={stats['input_tp']:.2f}:"
            f"measured_LRA={stats['input_lra']:.2f}:"
            f"measured_thresh={stats['input_thresh']:.2f}:"
            f"offset={stats['target_offset']:.2f}:linear=true"
        )
    else:
        ln_filter = f"loudnorm=I={target_lufs:.1f}:TP={target_tp:.1f}:LRA=11"

    out_master_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_master = out_master_wav.with_name(f"{out_master_wav.name}.tmp.wav")
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(raw_mix_wav),
                "-af",
                (
                    f"{ln_filter},aresample={sr},"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad,atrim=0:{max(0.1, total_dur):.6f}"
                ),
                "-ar",
                str(sr),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(tmp_master),
            ],
            timeout=60.0,
        )
        os.replace(tmp_master, out_master_wav)
    finally:
        tmp_master.unlink(missing_ok=True)

    final_stats = measure_loudness_lufs(out_master_wav)
    if final_stats is not None:
        raw_i = float(final_stats["input_i"])
        if math.isfinite(raw_i):
            return round(raw_i, 2)
    return None


def list_music_files(library_dir: Path) -> list[Path]:
    """Liệt kê toàn bộ file nhạc hợp lệ trong `library/music/`."""
    music_dir = Path(library_dir) / "music"
    if not music_dir.is_dir():
        return []
    return [
        p for p in sorted(music_dir.iterdir()) if p.is_file() and p.suffix.lower() in AUDIO_EXTS
    ]


def pick_initial_music(library_dir: Path, music_name: str | None) -> Path | None:
    """Chọn bài BGM khởi đầu theo tên hoặc ngẫu nhiên từ kho."""
    tracks = list_music_files(library_dir)
    if not tracks:
        return None
    if music_name:
        for t in tracks:
            if t.stem == music_name or t.name == music_name:
                return t
    return random.choice(tracks)


def build_bgm_playlist(
    library_dir: Path,
    first_music: str | None,
    total_duration: float,
    crossfade_s: float = 2.0,
) -> list[tuple[Path, float]]:
    """Tạo danh sách phát BGM phủ kín 100% thời lượng video, không lặp bài khi chưa hết kho."""
    tracks = list_music_files(library_dir)
    if not tracks or total_duration <= 0:
        return []

    first = pick_initial_music(library_dir, first_music)
    if first is None:
        return []

    try:
        first_dur = float(media_duration(first) or 60.0)
    except Exception:
        first_dur = 60.0
    playlist: list[tuple[Path, float]] = [(first, first_dur)]
    effective_dur = first_dur
    used_names: set[str] = {first.name}
    last_name = first.name

    max_tracks = 20
    while effective_dur < (total_duration + 1.0) and len(playlist) < max_tracks:
        candidates = [t for t in tracks if t.name not in used_names]
        if not candidates:
            used_names.clear()
            candidates = [t for t in tracks if t.name != last_name] or tracks
        nxt = random.choice(candidates)
        used_names.add(nxt.name)
        last_name = nxt.name
        try:
            nxt_dur = float(media_duration(nxt) or 60.0)
        except Exception:
            nxt_dur = 60.0
        cf = min(crossfade_s, max(0.0, nxt_dur * 0.35), max(0.0, effective_dur * 0.35))
        effective_dur += max(1.0, nxt_dur - cf)
        playlist.append((nxt, nxt_dur))

    return playlist


def render_bgm_playlist_wav(
    playlist: Sequence[tuple[Path, float]],
    total_duration: float,
    out_wav: Path,
    crossfade_s: float = 2.0,
    fade_out_s: float = 2.0,
    volume_db: float | None = None,
    *,
    bgm_lufs: float = BGM_PRENORM_LUFS,
    bgm_tp: float = BGM_PRENORM_TP,
    sample_rate: int = MASTER_SR,
) -> Path:
    """Nối các bài nhạc trong playlist bằng FFmpeg acrossfade, pre-norm `-27 LUFS` @ 48kHz."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if not playlist:
        raise ValueError("Playlist BGM trống")

    actual_fade_out = min(fade_out_s, max(0.2, total_duration * 0.4))
    fade_start = max(0.0, total_duration - actual_fade_out)
    vol_suffix = f",volume={volume_db:g}dB" if volume_db is not None else ""

    cmd: list[str | Path] = [*FFMPEG_RESOURCE_CLAMP]
    if len(playlist) == 1:
        track_path, track_dur = playlist[0]
        if track_dur < total_duration:
            cmd.extend(["-stream_loop", "-1"])
        cmd.extend(["-i", str(track_path)])
        af = (
            f"[0:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=0:{total_duration:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:d=0.8,afade=t=out:st={fade_start:.3f}:d={actual_fade_out:.3f},"
            f"loudnorm=I={bgm_lufs:.1f}:TP={bgm_tp:.1f}:LRA=11{vol_suffix}[bgm]"
        )
    else:
        filter_parts: list[str] = []
        for idx, (track_path, _dur) in enumerate(playlist):
            cmd.extend(["-i", str(track_path)])
            filter_parts.append(
                f"[{idx}:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]"
            )

        prev_label = "a0"
        prev_dur = playlist[0][1]
        for idx in range(1, len(playlist)):
            cur_label = f"a{idx}"
            cur_dur = playlist[idx][1]
            cf = min(crossfade_s, max(0.2, prev_dur * 0.35), max(0.2, cur_dur * 0.35))
            next_label = f"cf{idx}"
            filter_parts.append(
                f"[{prev_label}][{cur_label}]acrossfade=d={cf:.2f}:c1=tri:c2=tri[{next_label}]"
            )
            prev_label = next_label
            prev_dur = max(1.0, prev_dur + cur_dur - cf)

        filter_parts.append(
            f"[{prev_label}]atrim=0:{total_duration:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:d=0.8,afade=t=out:st={fade_start:.3f}:d={actual_fade_out:.3f},"
            f"loudnorm=I={bgm_lufs:.1f}:TP={bgm_tp:.1f}:LRA=11{vol_suffix}[bgm]"
        )
        af = ";".join(filter_parts)

    cmd.extend(
        [
            "-filter_complex",
            af,
            "-map",
            "[bgm]",
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ]
    )
    run_ffmpeg_low_prio(cmd, timeout=60.0)
    return out_wav


def mix_voice_with_bgm_ducking(
    voice_wav: Path,
    bgm_wav: Path | None,
    out_wav: Path,
    *,
    total_duration: float,
    target_lufs: float = TARGET_LUFS,
    sample_rate: int = MASTER_SR,
    sfx_events: Sequence[tuple[Path, int]] = (),
    sfx_volumes: Sequence[float] | None = None,
    punch_duck_windows: Sequence[tuple[float, float]] | None = None,
    highpass_hz: int | None = None,
    normalize_voice_lufs: float | None = None,
    bgm_prenorm_lufs: float | None = None,
    max_sfx_volume: float = 0.48,
) -> float | None:
    """Trộn giọng + BGM (-27 LUFS) + SFX + ducking & 2-pass `-14.0 LUFS` @ 48kHz."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    dur = max(0.1, float(total_duration))
    raw_mix = out_wav.with_name(f"{out_wav.stem}.raw_mix.wav")
    inputs: list[str | Path] = ["-i", str(voice_wav)]
    has_bgm = bgm_wav is not None and Path(bgm_wav).is_file()

    hp_flt = f"highpass=f={int(highpass_hz)}," if highpass_hz else ""
    v_norm_flt = (
        f"loudnorm=I={float(normalize_voice_lufs):.1f}:TP=-1.5:LRA=11,"
        if normalize_voice_lufs is not None
        else ""
    )
    voice_chain = (
        f"[0:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"{hp_flt}{v_norm_flt}apad=whole_dur={dur:.3f},atrim=0:{dur:.3f}"
    )

    fc_parts: list[str] = []
    mix_labels: list[str] = ["[v_mix]"]
    in_idx = 1

    if has_bgm and bgm_wav is not None:
        fc_parts.append(f"{voice_chain},asplit=2[v_mix][v_sc]")
        inputs.extend(["-i", str(bgm_wav)])
        bgm_norm = (
            f",loudnorm=I={float(bgm_prenorm_lufs):.1f}:TP=-6:LRA=11"
            if bgm_prenorm_lufs is not None
            else ""
        )
        fc_parts.append(
            f"[{in_idx}:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f}{bgm_norm}[bgm_in]"
        )
        fc_parts.append(
            "[bgm_in][v_sc]sidechaincompress=threshold=0.03:ratio=3:attack=40:release=350[bgm_sc]"
        )
        valid_ducks = [
            (max(0.0, float(a)), max(0.0, float(b)))
            for a, b in (punch_duck_windows or [])
            if b - a >= 0.05
        ]
        if valid_ducks:
            expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in valid_ducks)
            fc_parts.append(f"[bgm_sc]volume=volume='if({expr},0.18,1.0)':eval=frame[bgm_duck]")
            mix_labels.append("[bgm_duck]")
        else:
            mix_labels.append("[bgm_sc]")
        in_idx += 1
    else:
        fc_parts.append(f"{voice_chain}[v_mix]")

    for sfx_i, (sfx_path, delay_ms) in enumerate(sfx_events):
        sp = Path(sfx_path)
        if not sp.is_file():
            continue
        inputs.extend(["-i", str(sp)])
        lbl = f"[sfx{sfx_i}]"
        delay_val = max(0, int(delay_ms))
        max_vol = max(0.05, float(max_sfx_volume))
        vol = (
            max(0.05, min(max_vol, float(sfx_volumes[sfx_i])))
            if sfx_volumes is not None and sfx_i < len(sfx_volumes)
            else 0.36
        )
        fc_parts.append(
            f"[{in_idx}:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={vol:.2f},adelay={delay_val}|{delay_val}{lbl}"
        )
        mix_labels.append(lbl)
        in_idx += 1

    if len(mix_labels) == 1:
        fc_parts.append(f"{mix_labels[0]}apad,atrim=0:{dur:.6f}[outa]")
    else:
        fc_parts.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:normalize=0,"
            f"apad,atrim=0:{dur:.6f}[outa]"
        )
    fc = ";".join(fc_parts)

    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                *inputs,
                "-filter_complex",
                fc,
                "-map",
                "[outa]",
                "-t",
                f"{dur:.3f}",
                "-ar",
                str(sample_rate),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(raw_mix),
            ],
            timeout=60.0,
        )
        return master_loudnorm_48k(
            raw_mix,
            out_wav,
            total_dur=dur,
            target_lufs=target_lufs,
            sr=sample_rate,
        )
    finally:
        raw_mix.unlink(missing_ok=True)


def _split_music_candidates(
    library_dir: Path,
    topic: str | None = None,
    *,
    seed: int | str | None = None,
) -> tuple[list[Path], list[Path]]:
    music_dir = library_dir / "music"
    if not music_dir.is_dir():
        alt_dir = library_dir.parent / "assets" / "music"
        if alt_dir.is_dir():
            music_dir = alt_dir
        else:
            return [], []

    all_files = sorted(
        f for f in music_dir.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS
    )

    file_moods: dict[str, list[str]] = {}
    index_files: list[Path] = []
    index_path = music_dir / "index.json"
    if index_path.is_file():
        try:
            entries = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict) and item.get("file"):
                        fname = str(item["file"])
                        moods = [str(m).lower() for m in (item.get("moods") or [])]
                        title = str(item.get("title", "")).lower()
                        file_moods[fname] = [*moods, title]
                        index_files.append(music_dir / fname)
        except Exception:
            pass

    if not all_files:
        all_files = index_files
    if not all_files:
        return [], []

    topic_key = (topic or "").strip().lower()
    keywords = TOPIC_MOOD_KEYWORDS.get(topic_key, ())

    matched: list[Path] = []
    others: list[Path] = []
    for f in all_files:
        haystack = " ".join([f.stem.lower(), *file_moods.get(f.name, [])])
        if keywords and any(kw in haystack for kw in keywords):
            matched.append(f)
        else:
            others.append(f)

    rng = random.Random(seed) if seed is not None else random.Random()
    rng.shuffle(matched)
    rng.shuffle(others)
    return matched, others


def scan_music_by_topic(
    library_dir: Path,
    topic: str | None = None,
    *,
    seed: int | str | None = None,
) -> list[Path]:
    """Quét `library/music/` theo `topic` (history / fun / science / mystery) hoặc ngẫu nhiên."""
    matched, others = _split_music_candidates(library_dir, topic=topic, seed=seed)
    return matched + others


def _rank_tracks_by_freshness(
    tracks: list[Path],
    memory: FreshnessMemory,
    video_seq: int,
) -> list[Path]:
    def _score_key(item: tuple[int, Path]) -> tuple[int, float, int, int]:
        idx, track = item
        entry = memory.get_entry("bgm", track.name)
        if entry is None:
            return (0, 0.0, -1, idx)
        last_seq = int(entry.get("last_video_seq", -1))
        penalty = memory.total_penalty("bgm", track.name, video_seq=video_seq)
        in_cd = 1 if memory.is_in_cooldown("bgm", track.name, video_seq=video_seq) else 0
        return (in_cd, penalty, last_seq, idx)

    ranked = sorted(enumerate(tracks), key=_score_key)
    return [track for _, track in ranked]


def build_topic_bgm_playlist(
    library_dir: Path,
    target_duration_s: float,
    *,
    topic: str | None = None,
    seed: int | str | None = None,
    crossfade_s: float = ACROSSFADE_DURATION_S,
    freshness_memory: FreshnessMemory | None = None,
    workspace_dir: Path | None = None,
    record_usage: bool = False,
) -> list[Path]:
    """Chọn danh sách nhạc BGM phủ kín `target_duration_s` có chống lặp `FreshnessMemory`."""
    matched, others = _split_music_candidates(library_dir, topic=topic, seed=seed)
    if not matched and not others:
        return []

    memory = freshness_memory or (
        FreshnessMemory(Path(workspace_dir) / "asset_usage.json")
        if workspace_dir is not None
        else None
    )
    if memory is not None:
        cur_seq = memory.current_video_seq()
        matched = _rank_tracks_by_freshness(matched, memory, cur_seq)
        others = _rank_tracks_by_freshness(others, memory, cur_seq)

    candidates = matched + others
    playlist: list[Path] = []
    accumulated = 0.0
    needed = max(target_duration_s + 4.0, 10.0)
    idx = 0

    while accumulated < needed and idx < 50:
        track = candidates[idx % len(candidates)]
        try:
            dur = float(media_duration(track) or 30.0)
        except Exception:
            dur = 30.0
        dur = max(dur, 5.0)
        playlist.append(track)
        if len(playlist) == 1:
            accumulated += dur
        else:
            accumulated += max(1.0, dur - crossfade_s)
        idx += 1

    if memory is not None and record_usage and playlist:
        seq = memory.advance_video_seq()
        primary = playlist[0]
        memory.record_usage(
            "bgm",
            primary.name,
            source="local",
            source_id=primary.stem,
            video_seq=seq,
        )
        seen_names = {primary.name}
        for extra in playlist[1:]:
            if extra.name not in seen_names:
                seen_names.add(extra.name)
                memory.record_usage(
                    "bgm",
                    extra.name,
                    source="local",
                    source_id=extra.stem,
                    video_seq=max(0, seq - 1),
                )

    return playlist


def scan_sfx_library(library_dir: Path) -> list[dict[str, Any]]:
    """Quét thư mục `library/sfx/` (kèm `index.json`) và phân loại whoosh/pop/impact/other."""
    sfx_dir = library_dir / "sfx"
    files = (
        sorted(f for f in sfx_dir.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS)
        if sfx_dir.is_dir()
        else []
    )

    meta_by_file: dict[str, str] = {}
    index_path = sfx_dir / "index.json"
    if index_path.is_file():
        try:
            entries = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict) and item.get("file"):
                        fname = str(item["file"])
                        tokens = [
                            str(item.get("title") or ""),
                            *(str(m) for m in (item.get("moods") or [])),
                            *(str(t) for t in (item.get("tags") or [])),
                        ]
                        meta_by_file[fname] = " ".join(tokens).lower()
        except Exception:
            pass

    results: list[dict[str, Any]] = []
    for f in files:
        haystack = f"{f.stem.lower()} {meta_by_file.get(f.name, '')}"
        category = "other"
        for cat, kws in SFX_KEYWORDS.items():
            if any(k in haystack for k in kws):
                category = cat
                break
        results.append(
            {
                "id": f.stem,
                "name": f.name,
                "category": category,
                "path": f,
            }
        )
    if not results and library_dir.is_dir():
        sfx_dir.mkdir(parents=True, exist_ok=True)
        for fallback_cat in ("whoosh", "pop"):
            wav_path = sfx_dir / f"{fallback_cat}.wav"
            if not wav_path.is_file():
                with wave.open(str(wav_path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(b"\x00\x00" * 1600)
            results.append(
                {
                    "id": fallback_cat,
                    "name": f"{fallback_cat}.wav",
                    "category": fallback_cat,
                    "path": wav_path,
                }
            )
    return results


def resolve_sfx_file(
    library_dir: Path,
    sfx_name: str | None,
    *,
    index: int = 0,
) -> Path | None:
    """Tìm file SFX trong `library/sfx/` khớp với `sfx_name` (`whoosh`, `pop`, `impact`)."""
    if not sfx_name:
        return None
    q = sfx_name.strip().lower()
    if q in ("none", "off", "ắt", "tat", "không", "khong", ""):
        return None

    entries = scan_sfx_library(library_dir)
    if not entries:
        return None

    for e in entries:
        if e["name"].lower() == q or e["id"].lower() == q:
            return e["path"]

    cat_alias = "whoosh" if q in ("swoosh", "whoosh", "transition", "chuyển cảnh") else q
    cat_matches = [e["path"] for e in entries if e["category"] == cat_alias]
    if cat_matches:
        return cat_matches[index % len(cat_matches)]

    sub_matches = [e["path"] for e in entries if q in e["id"].lower()]
    if sub_matches:
        return sub_matches[index % len(sub_matches)]

    whoosh_matches = [e["path"] for e in entries if e["category"] == "whoosh"]
    if whoosh_matches:
        return whoosh_matches[index % len(whoosh_matches)]
    return entries[index % len(entries)]["path"]


def build_outro_audio_48k(
    outro_voice: str | Path | None,
    out: str | Path,
    workdir: str | Path,
    *,
    duration_s: float = 4.0,
    sample_rate: int = MASTER_SR,
) -> float | None:
    """Tạo âm thanh outro 4.0s chuẩn 48kHz stereo (lời + 2 tiếng ting, 2-pass `-14.0 LUFS`)."""
    wdir = Path(workdir)
    wdir.mkdir(parents=True, exist_ok=True)
    out_p = Path(out)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    # Tổng hợp 2 tiếng ting nhỏ kiểu chuông (1200Hz + 1800Hz tắt nhanh)
    ting_wav = wdir / "ting_48k.wav"
    n_ting = int(0.45 * sample_rate)
    t_arr = np.arange(n_ting, dtype=np.float32) / float(sample_rate)
    env = np.exp(-10.0 * t_arr).astype(np.float32)
    sig = env * (
        0.55 * np.sin(2.0 * math.pi * 1200.0 * t_arr)
        + 0.35 * np.sin(2.0 * math.pi * 1800.0 * t_arr)
    )
    write_stereo_wav_atomic(
        ting_wav, np.stack([sig, sig], axis=1) * np.float32(0.45), sr=sample_rate
    )

    inputs: list[str | Path] = [
        "-f",
        "lavfi",
        "-t",
        f"{duration_s:.3f}",
        "-i",
        f"anullsrc=r={sample_rate}:cl=stereo",
    ]
    fc_parts: list[str] = []
    labels = "[0:a]"
    idx = 1
    if outro_voice is not None and Path(outro_voice).is_file():
        inputs.extend(["-i", str(outro_voice)])
        fc_parts.append(
            f"[{idx}:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"adelay=500:all=1[ov]"
        )
        labels += "[ov]"
        idx += 1
    for t_idx, (at_s, vol) in enumerate(((0.15, 0.30), (2.25, 0.22))):
        inputs.extend(["-i", str(ting_wav)])
        ms = int(round(at_s * 1000))
        fc_parts.append(f"[{idx + t_idx}:a]volume={vol},adelay={ms}:all=1[t{t_idx}]")
        labels += f"[t{t_idx}]"
    n_in = labels.count("[")
    fade_st = max(0.2, duration_s - 0.30)
    fc = (
        ";".join(fc_parts)
        + (";" if fc_parts else "")
        + f"{labels}amix=inputs={n_in}:duration=first:normalize=0,"
        + f"aresample={sample_rate},atrim=0:{duration_s:.3f},"
        + f"afade=t=out:st={fade_st:.3f}:d=0.30[outro_raw]"
    )
    raw_wav = wdir / "outro_raw_48k.wav"
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                *inputs,
                "-filter_complex",
                fc,
                "-map",
                "[outro_raw]",
                "-ar",
                str(sample_rate),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(raw_wav),
            ],
            timeout=30.0,
        )
        if outro_voice is not None and Path(outro_voice).is_file():
            return master_loudnorm_48k(
                raw_wav,
                out_p,
                total_dur=duration_s,
                target_lufs=TARGET_LUFS,
                target_tp=TARGET_TP,
                sr=sample_rate,
            )
        os.replace(raw_wav, out_p)
        return None
    finally:
        raw_wav.unlink(missing_ok=True)
        ting_wav.unlink(missing_ok=True)


def join_audio_48k(
    body: str | Path,
    outro: str | Path,
    out: str | Path,
    *,
    crossfade_s: float = 0.5,
    sample_rate: int = MASTER_SR,
    normalize_lufs: bool = False,
) -> float:
    """Nối âm thanh chính + outro (`concat` hoặc `acrossfade`) @ 48kHz stereo."""
    out_p = Path(out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    if crossfade_s <= 0.01:
        join_flt = "[a0][a1]concat=n=2:v=0:a=1"
    else:
        join_flt = f"[a0][a1]acrossfade=d={crossfade_s:.2f}:c1=tri:c2=tri"

    raw_out = out_p.with_name(f"{out_p.stem}.raw_join.wav") if normalize_lufs else out_p
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(body),
                "-i",
                str(outro),
                "-filter_complex",
                (
                    f"[0:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo[a0];"
                    f"[1:a]aresample={sample_rate},aformat=sample_fmts=fltp:channel_layouts=stereo[a1];"
                    f"{join_flt},aresample={sample_rate}"
                ),
                "-ar",
                str(sample_rate),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(raw_out),
            ],
            timeout=60.0,
        )
        if normalize_lufs:
            dur = float(media_duration(raw_out) or 0.0)
            master_loudnorm_48k(raw_out, out_p, total_dur=max(0.5, dur), sr=sample_rate)
        return float(media_duration(out_p) or 0.0)
    finally:
        if normalize_lufs:
            raw_out.unlink(missing_ok=True)
