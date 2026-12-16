"""Lõi xử lý & trộn âm thanh dùng chung cho toàn studio (BGM, SFX, clean TTS, -14 LUFS).

Cô lập hoàn toàn khỏi `core/`, `postv/`, `stickv/`, `chatting/` và `viralls/`.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from hbt.pipeline.ffutil import ffmpeg_exe, media_duration
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    build_acrossfade_filter_graph,
    run_ffmpeg_low_prio,
)

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}
MASTER_SR = 48000
MASTER_CH = 2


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
    mono = arr.reshape(-1, ch)[:, 0] if ch > 1 else arr
    n_samples = len(mono)
    win = max(1, int(sr * 0.010))
    n_wins = n_samples // win
    if n_wins < 4:
        return empty

    rms = np.sqrt(np.mean(mono[: n_wins * win].reshape(n_wins, win) ** 2, axis=1))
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
) -> Path | None:
    """Nối nhạc nền và ĐỌC THẬT từ `start_sec` (`-ss`) để bỏ qua đoạn intro mỏng/im lặng."""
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
        f"loudnorm=I=-24:TP=-4:LRA=11[bgm_norm]"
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
    target_lufs: float = -14.0,
    sr: int = MASTER_SR,
) -> float | None:
    """Chuẩn hóa hỗn hợp cuối bằng loudnorm 2-pass về `-14 ± 1 LUFS` @ 48kHz stereo."""
    stats = measure_loudness_lufs(raw_mix_wav)
    if stats is not None and -60.0 < stats.get("input_i", -99.0) < 0.0:
        ln_filter = (
            f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11:"
            f"measured_I={stats['input_i']:.2f}:"
            f"measured_TP={stats['input_tp']:.2f}:"
            f"measured_LRA={stats['input_lra']:.2f}:"
            f"measured_thresh={stats['input_thresh']:.2f}:"
            f"offset={stats['target_offset']:.2f}:linear=true"
        )
    else:
        ln_filter = f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11"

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
    return round(float(final_stats["input_i"]), 2) if final_stats else None
