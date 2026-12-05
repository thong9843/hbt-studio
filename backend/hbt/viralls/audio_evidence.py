"""Phát hiện shot hành động / thoại sạch trong video nguồn để chèn dẫn chứng chuẩn xác."""

from __future__ import annotations

import math
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from hbt.pipeline.ffutil import ffmpeg_exe
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, WINDOWS_LOW_PRIO_FLAGS
from hbt.viralls.models import ShotAudioTag, ShotInfo

_AUDIO_SR = 16000
_TIME_LINE_RE = re.compile(r"^\s*\[(?:(\d+):)?(\d+(?:\.\d+)?)s?\]\s*(.*)$")


def parse_transcript_speech_intervals(transcript: str) -> list[tuple[float, float]]:
    """Tách các khoảng giây `[start, end]` có lời thoại từ transcript gốc/Whisper."""
    if not (transcript or "").strip():
        return []
    anchors: list[tuple[float, int]] = []
    for line in transcript.splitlines():
        m = _TIME_LINE_RE.match(line)
        if not m:
            continue
        mins = int(m.group(1) or 0)
        secs = float(m.group(2))
        t0 = max(0.0, mins * 60.0 + secs)
        text_body = re.sub(r"\[[^\]]+\]", " ", m.group(3) or "").strip()
        n_words = len(re.findall(r"[^\W_]+", text_body))
        if n_words <= 0:
            continue
        anchors.append((t0, n_words))

    if not anchors:
        return []
    anchors.sort(key=lambda r: r[0])
    intervals: list[tuple[float, float]] = []
    for idx, (t0, n_words) in enumerate(anchors):
        est_dur = max(1.0, min(6.0, n_words / 2.6))
        t1 = t0 + est_dur
        if idx + 1 < len(anchors):
            next_t = anchors[idx + 1][0]
            if next_t > t0:
                t1 = min(t1, next_t)
        if t1 > t0 + 0.1:
            intervals.append((round(t0, 3), round(t1, 3)))
    return intervals


def _extract_mono_16k_float32(source_path: Path) -> np.ndarray:
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        *FFMPEG_RESOURCE_CLAMP,
        "-i",
        str(source_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(_AUDIO_SR),
        "-f",
        "s16le",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=45.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return np.zeros(0, dtype=np.float32)
        n_even = len(proc.stdout) - (len(proc.stdout) % 2)
        if n_even <= 0:
            return np.zeros(0, dtype=np.float32)
        return np.frombuffer(proc.stdout[:n_even], dtype="<i2").astype(np.float32) / 32768.0
    except Exception:
        return np.zeros(0, dtype=np.float32)


def _dbfs(linear: float) -> float:
    return round(20.0 * math.log10(max(1e-6, float(linear))), 2)


def _compute_spectral_flux(seg: np.ndarray) -> float:
    hop = int(0.05 * _AUDIO_SR)
    if len(seg) < hop * 2:
        return 0.0
    n_frames = len(seg) // hop
    frames = seg[: n_frames * hop].reshape(n_frames, hop)
    win = np.hanning(hop).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * win[None, :], axis=1))
    norms = np.maximum(1e-6, np.sum(spec, axis=1, keepdims=True))
    spec_norm = spec / norms
    diff = np.maximum(0.0, spec_norm[1:] - spec_norm[:-1])
    return round(float(np.mean(np.sum(diff, axis=1))), 4)


def _overlap_ratio(start: float, end: float, intervals: Sequence[tuple[float, float]]) -> float:
    span = max(0.05, end - start)
    ov = sum(max(0.0, min(end, i_e) - max(start, i_s)) for i_s, i_e in intervals)
    return round(min(1.0, ov / span), 3)


def analyze_shot_audio_highlights(
    source_path: Path,
    shots: Sequence[ShotInfo],
    *,
    transcript: str = "",
    speech_intervals: Sequence[tuple[float, float]] | None = None,
) -> list[ShotInfo]:
    """Gắn nhãn `audio_tag` + `peak_dbfs`/`rms_dbfs`/`speech_ratio` cho từng shot nguồn."""
    if not shots:
        return []
    src = Path(source_path)
    intervals = (
        list(speech_intervals)
        if speech_intervals is not None
        else parse_transcript_speech_intervals(transcript)
    )
    samples = _extract_mono_16k_float32(src) if src.is_file() else np.zeros(0, dtype=np.float32)

    out: list[ShotInfo] = []
    for sh in shots:
        span = max(0.05, sh.end - sh.start)
        speech_r = _overlap_ratio(sh.start, sh.end, intervals) if intervals else 0.0
        s0 = max(0, min(len(samples), int(round(sh.start * _AUDIO_SR))))
        s1 = max(s0, min(len(samples), int(round(sh.end * _AUDIO_SR))))
        seg = samples[s0:s1]

        if len(seg) == 0:
            peak_db = -90.0
            rms_db = -90.0
            flux = 0.0
        else:
            peak_val = float(np.max(np.abs(seg)))
            rms_val = float(np.sqrt(np.mean(seg * seg)))
            peak_db = _dbfs(peak_val)
            rms_db = _dbfs(rms_val)
            flux = _compute_spectral_flux(seg)

        tag: ShotAudioTag
        if speech_r < 0.15 and peak_db > -18.0 and (rms_db > -32.0 or flux > 0.015) and span >= 0.8:
            tag = "clean_action"
        elif 1.5 <= span <= 3.5 and 0.15 <= speech_r <= 0.65 and peak_db > -20.0:
            tag = "clean_quote"
        elif speech_r >= 0.40 or (speech_r >= 0.15 and span > 3.5 and peak_db > -26.0):
            tag = "host_speech"
        else:
            tag = "quiet_or_music"

        out.append(
            sh.model_copy(
                update={
                    "audio_tag": tag,
                    "peak_dbfs": peak_db,
                    "rms_dbfs": rms_db,
                    "speech_ratio": speech_r,
                }
            )
        )
    return out
