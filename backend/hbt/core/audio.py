"""Nhạc nền BGM thông minh (FreshnessMemory) & Audio Director nhịp kịch tính cho HBT Core.

- Quét `library/music/` theo `topic` (`history / fun / science / mystery`) qua `FreshnessMemory`
  (`workspace/asset_usage.json`) để 2 video liên tiếp không lặp cùng 1 bài BGM.
- Siết khoảng lặng chết thừa ở ranh giới giọng đọc (khớp chặt timeline Whisper Karaoke).
- Chèn SFX chuyển nhịp / cú punch (`library/sfx/` + `index.json`) và ducking BGM ngắn
  (`~0.28s`) ngay trước cảnh punchline/twist.
- Chuẩn hóa và đo loudness đầu ra `-14 LUFS`, `aac 48000Hz`, kẹp tài nguyên
  `FFMPEG_RESOURCE_CLAMP` + `BELOW_NORMAL_PRIORITY_CLASS`.
"""

from __future__ import annotations

import logging
import os
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hbt.core.models import SegmentVoiceTiming
from hbt.core.voice import LEAD_PAD_US, SAMPLE_RATE, _read_mono_16bit_pcm, trim_wav_speech_bounds
from hbt.shared.audio_mix import (
    BGM_PRENORM_LUFS,
)
from hbt.shared.audio_mix import (
    build_topic_bgm_playlist as build_topic_bgm_playlist,
)
from hbt.shared.audio_mix import (
    measure_loudness_lufs as measure_loudness_lufs,
)
from hbt.shared.audio_mix import (
    prepare_sfx_clip as _shared_prepare_sfx_clip,
)
from hbt.shared.audio_mix import (
    render_smart_bgm_wav as _shared_render_smart_bgm_wav,
)
from hbt.shared.audio_mix import (
    resolve_sfx_file as resolve_sfx_file,
)
from hbt.shared.audio_mix import (
    scan_music_by_topic as scan_music_by_topic,
)
from hbt.shared.audio_mix import (
    scan_sfx_library as scan_sfx_library,
)
from hbt.shared.ffmpeg_utils import ACROSSFADE_DURATION_S
from hbt.shared.ffmpeg_utils import (
    build_acrossfade_filter_graph as build_acrossfade_filter_graph,
)

logger = logging.getLogger(__name__)

_PUNCHLINE_CUES: tuple[str, ...] = (
    "nhưng khoan",
    "sự thật",
    "bất ngờ",
    "ngờ đâu",
    "thực chất",
    "ít ai ngờ",
    "không ngờ",
    "choáng",
    "bí mật",
    "cú twist",
)


def render_smart_bgm_wav(
    playlist: list[Path],
    target_duration_s: float,
    out_wav: Path,
    *,
    crossfade_s: float = ACROSSFADE_DURATION_S,
) -> Path | None:
    """Ủy quyền sang `hbt.shared.audio_mix.render_smart_bgm_wav` (-27 LUFS @ 48kHz)."""
    return _shared_render_smart_bgm_wav(
        playlist,
        target_duration_s,
        out_wav,
        crossfade_s=crossfade_s,
        bgm_lufs=BGM_PRENORM_LUFS,
    )


def prepare_core_sfx_clip(sfx_src: Path, out_wav: Path, max_dur_s: float = 0.75) -> Path:
    """Ủy quyền sang `hbt.shared.audio_mix.prepare_sfx_clip` (48kHz stereo clamped)."""
    return _shared_prepare_sfx_clip(sfx_src, out_wav, max_dur_s=max_dur_s)


def tighten_core_voice_timings(
    timings: list[SegmentVoiceTiming],
    out_dir: Path,
    *,
    max_leading_silence_s: float = 0.06,
    max_trailing_silence_s: float = 0.10,
    inter_segment_gap_s: float = 0.24,
) -> list[SegmentVoiceTiming]:
    """Siết khoảng lặng chết thừa ở ranh giới từng phân đoạn giọng đọc mà vẫn giữ nguyên
    mạch thời gian nhất quán để Whisper Karaoke và hình ảnh khớp tuyệt đối.
    """
    if not timings:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    trimmed_entries: list[tuple[SegmentVoiceTiming, Path, int]] = []

    for idx, timing in enumerate(timings, start=1):
        wav_path = Path(timing.wav_path)
        if not wav_path.is_file():
            return list(timings)
        try:
            pcm = _read_mono_16bit_pcm(wav_path, SAMPLE_RATE)
        except Exception:
            return list(timings)

        total_frames = len(pcm) // 2
        total_s = total_frames / SAMPLE_RATE if total_frames else 0.0
        if total_s < 0.25:
            return list(timings)

        speech_lo, speech_hi = trim_wav_speech_bounds(wav_path)
        keep_lo = max(0.0, speech_lo - max_leading_silence_s)
        keep_hi = min(total_s, speech_hi + max_trailing_silence_s)
        if keep_hi - keep_lo < 0.25:
            keep_lo, keep_hi = 0.0, total_s

        lo_frame = max(0, min(total_frames - 1, int(round(keep_lo * SAMPLE_RATE))))
        hi_frame = max(lo_frame + 1, min(total_frames, int(round(keep_hi * SAMPLE_RATE))))
        sliced_pcm = pcm[lo_frame * 2 : hi_frame * 2]

        dest_wav = out_dir / f"trimmed_{idx:02d}.wav"
        tmp_wav = dest_wav.with_suffix(".wav.tmp")
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(sliced_pcm)
        os.replace(tmp_wav, dest_wav)

        dur_us = int(round((len(sliced_pcm) // 2) * 1_000_000 / SAMPLE_RATE))
        trimmed_entries.append((timing, dest_wav, dur_us))

    gap_us = max(80_000, int(round(inter_segment_gap_s * 1_000_000)))
    cursor_us = LEAD_PAD_US
    updated: list[SegmentVoiceTiming] = []
    for idx, (orig, dest_wav, dur_us) in enumerate(trimmed_entries):
        start_us = cursor_us
        end_us = start_us + dur_us
        updated.append(
            orig.model_copy(
                update={
                    "wav_path": str(dest_wav),
                    "start_us": start_us,
                    "end_us": end_us,
                    "duration_us": dur_us,
                    "start_s": round(start_us / 1_000_000, 6),
                    "end_s": round(end_us / 1_000_000, 6),
                    "duration_s": round(dur_us / 1_000_000, 6),
                }
            )
        )
        if idx < len(trimmed_entries) - 1:
            cursor_us = end_us + gap_us

    return updated


def compute_punch_duck_windows(
    segments: Sequence[Any],
    scene_starts: Sequence[float],
    *,
    duck_duration_s: float = 0.28,
) -> list[tuple[float, float]]:
    """Tính các khoảng thời gian (`0.25–0.3s`) ngắt/hạ sâu BGM ngay trước cảnh punchline/twist."""
    windows: list[tuple[float, float]] = []
    dur_s = max(0.15, min(0.45, float(duck_duration_s)))
    for idx, (seg, start_s) in enumerate(zip(segments, scene_starts, strict=False)):
        if idx == 0 or start_s <= 0.15:
            continue
        is_punch = bool(getattr(seg, "punch", False))
        sfx = str(getattr(seg, "sfx", "") or "").strip().lower()
        sticker = str(getattr(seg, "sticker", "") or "").strip().lower()
        text_low = str(getattr(seg, "text", "") or "").strip().lower()
        has_twist_cue = any(cue in text_low for cue in _PUNCHLINE_CUES)
        if is_punch or sfx == "impact" or sticker in ("shock", "warning") or has_twist_cue:
            w_end = round(float(start_s), 3)
            w_start = max(0.0, round(w_end - dur_s, 3))
            if w_end - w_start >= 0.08:
                if windows and w_start < windows[-1][1]:
                    w_start = windows[-1][1]
                if w_end - w_start >= 0.05:
                    windows.append((w_start, w_end))
    return windows
