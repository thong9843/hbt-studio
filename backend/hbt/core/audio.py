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

import json
import logging
import os
import random
import re
import subprocess
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hbt.core.models import SegmentVoiceTiming
from hbt.core.voice import LEAD_PAD_US, SAMPLE_RATE, _read_mono_16bit_pcm, trim_wav_speech_bounds
from hbt.pipeline.ffutil import ffmpeg_exe, media_duration
from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.ffmpeg_utils import (
    ACROSSFADE_DURATION_S,
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    build_acrossfade_filter_graph,
    run_ffmpeg_low_prio,
)

logger = logging.getLogger(__name__)

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}

# Ánh xạ từ topic (history / fun / science / mystery) sang các từ khoá mood trong library/music/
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


def _split_music_candidates(
    library_dir: Path,
    topic: str | None = None,
    *,
    seed: int | str | None = None,
) -> tuple[list[Path], list[Path]]:
    """Quét `library/music/` trả về `(matched, others)` đã xáo trộn theo `seed`."""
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
    """Quét `library/music/` theo `topic` (history / fun / science / mystery) hoặc ngẫu nhiên.

    Ưu tiên các bài có `moods` hoặc tên khớp với chủ đề trước, sau đó nối thêm các bài còn lại
    để danh sách phát luôn đủ dài cho mọi thời lượng video.
    """
    matched, others = _split_music_candidates(library_dir, topic=topic, seed=seed)
    return matched + others


def _rank_tracks_by_freshness(
    tracks: list[Path],
    memory: FreshnessMemory,
    video_seq: int,
) -> list[Path]:
    """Sắp xếp nhạc theo độ mới trong `FreshnessMemory` (bài chưa dùng / cũ nhất lên đầu)."""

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


def _resolve_freshness_memory(
    freshness_memory: FreshnessMemory | None,
    workspace_dir: Path | None,
) -> FreshnessMemory | None:
    if freshness_memory is not None:
        return freshness_memory
    if workspace_dir is not None:
        return FreshnessMemory(Path(workspace_dir) / "asset_usage.json")
    return None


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
    """Chọn danh sách bài nhạc BGM sao cho tổng thời lượng sau khi trừ `acrossfade=d=2.0`
    luôn phủ kín toàn bộ `target_duration_s`. Nếu truyền `freshness_memory` hoặc `workspace_dir`,
    tự động ưu tiên bài chưa dùng/cũ nhất để 2 video liên tiếp không lặp cùng 1 bài BGM.
    """
    matched, others = _split_music_candidates(library_dir, topic=topic, seed=seed)
    if not matched and not others:
        return []

    memory = _resolve_freshness_memory(freshness_memory, workspace_dir)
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
        # Ghi nhận bài phụ ở seq-1 nếu có >1 bài để vòng kế tiếp vẫn ưu tiên né bài chính vừa phát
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


def render_smart_bgm_wav(
    playlist: list[Path],
    target_duration_s: float,
    out_wav: Path,
    *,
    crossfade_s: float = ACROSSFADE_DURATION_S,
) -> Path | None:
    """Nối danh sách nhạc nền bằng bộ lọc FFmpeg `acrossfade=d=2.0`, chọn điểm vào có nhạc
    (`pick_music_start`) và chuẩn hóa `-27 LUFS` đều ngay từ giây 0 (kẹp CPU + ưu tiên thấp)."""
    if not playlist:
        return None

    from hbt.pipeline.audio import pick_music_start

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if len(playlist) == 1:
        try:
            d0 = float(media_duration(playlist[0]) or 0.0)
        except Exception:
            d0 = 0.0
        if 0.0 < d0 < target_duration_s + 2.0:
            repeats = max(2, int((target_duration_s + 4.0) / max(d0 - crossfade_s, 2.0)) + 1)
            playlist = [playlist[0]] * min(repeats, 12)

    try:
        first_start = max(0.0, float(pick_music_start(playlist[0], target_duration_s)))
    except Exception:
        first_start = 0.0

    inputs: list[str | Path] = []
    for idx, track in enumerate(playlist):
        if idx == 0 and first_start > 0.0:
            inputs.extend(["-ss", f"{first_start:.3f}"])
        inputs.extend(["-i", track])

    fc, out_label = build_acrossfade_filter_graph(
        len(playlist),
        target_duration_s,
        crossfade_s=crossfade_s,
    )
    fade_out_st = max(0.0, target_duration_s - 1.5)
    fc_norm = (
        f"{fc};{out_label}"
        f"afade=t=in:st=0:d=0.8,"
        f"afade=t=out:st={fade_out_st:.3f}:d=1.5,"
        f"loudnorm=I=-27:TP=-6:LRA=11[bgm_norm]"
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
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            out_wav,
        ]
    )
    return out_wav if out_wav.is_file() else None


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

    # 1. Khớp chính xác tên file hoặc stem
    for e in entries:
        if e["name"].lower() == q or e["id"].lower() == q:
            return e["path"]

    # 2. Khớp theo category (whoosh / pop / impact)
    cat_alias = "whoosh" if q in ("swoosh", "whoosh", "transition", "chuyển cảnh") else q
    cat_matches = [e["path"] for e in entries if e["category"] == cat_alias]
    if cat_matches:
        return cat_matches[index % len(cat_matches)]

    # 3. Khớp chuỗi con trong tên file
    sub_matches = [e["path"] for e in entries if q in e["id"].lower()]
    if sub_matches:
        return sub_matches[index % len(sub_matches)]

    # 4. Mặc định trả về whoosh đầu tiên nếu có, hoặc file đầu tiên trong kho
    whoosh_matches = [e["path"] for e in entries if e["category"] == "whoosh"]
    if whoosh_matches:
        return whoosh_matches[index % len(whoosh_matches)]
    return entries[index % len(entries)]["path"]


def prepare_core_sfx_clip(sfx_src: Path, out_wav: Path, max_dur_s: float = 0.75) -> Path:
    """Chuẩn hoá SFX từ `library/sfx/` sang WAV 48kHz stereo ngắn gọn kèm fade-out."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    fade_st = max(0.1, max_dur_s - 0.18)
    af = (
        f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"atrim=0:{max_dur_s:.3f},asetpts=PTS-STARTPTS,"
        f"afade=t=out:st={fade_st:.3f}:d=0.18"
    )
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-i",
            sfx_src,
            "-af",
            af,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            out_wav,
        ]
    )
    return out_wav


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
        stderr = pr.stderr or ""
        m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, flags=re.DOTALL)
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
