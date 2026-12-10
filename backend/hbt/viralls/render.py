"""Unified Audio Director (-14 LUFS) & Pipeline Render Viralls (Preview 10s / Final 60fps)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import wave
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field

from hbt.config import BRAND_DIR, load_settings
from hbt.core.audio import (
    AUDIO_EXTS,
    _rank_tracks_by_freshness,
    measure_loudness_lufs,
    prepare_core_sfx_clip,
    render_smart_bgm_wav,
    resolve_sfx_file,
)
from hbt.pipeline.audio import build_outro_audio
from hbt.pipeline.ffutil import media_duration
from hbt.pipeline.render import whisper_alignment
from hbt.pipeline.text import display as clean_display_token
from hbt.pipeline.text import parse_voice
from hbt.pipeline.text import weight as token_weight
from hbt.pipeline.whisper import WhisperConfig, WhisperFailed, effective_model
from hbt.postv.voice import VoiceProvider
from hbt.postv.voice_normalize import normalize_postv_voice, strip_voice_noise
from hbt.shared.asset_director.director import AssetDirector
from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    WINDOWS_LOW_PRIO_FLAGS,
    probe_media_info,
    run_ffmpeg_low_prio,
)
from hbt.viralls.broll import (
    resolve_secondary_wikimedia_for_long_beats,
    resolve_viralls_wikimedia_broll,
)
from hbt.viralls.effects import (
    KaraokePhrase,
    KaraokeWord,
    group_karaoke_phrases,
    render_viralls_video_stream,
)
from hbt.viralls.models import STRONG_IMPACT_FX, VirallsProject, default_narrative_mode_for_tone
from hbt.viralls.packaging import generate_viralls_publish_kit, generate_viralls_thumbnails
from hbt.viralls.preflight import PreflightReport, run_viralls_preflight
from hbt.viralls.storage import save_viralls_project
from hbt.viralls.timelock import (
    TimeLockPlan,
    build_timelock_plan,
    synthesize_viralls_beats,
)
from hbt.viralls.vision_director import should_lock_source_video_only

logger = logging.getLogger(__name__)

MASTER_SR = 48000
MASTER_CH = 2
SILENCE_DROP_S = 0.28

_MOOD_TO_TOPIC: dict[str, str] = {
    "kich_tinh": "history",
    "drama": "history",
    "bi_an": "mystery",
    "mystery": "mystery",
    "hai_huoc": "fun",
    "fun": "fun",
    "khoa_hoc": "science",
    "science": "science",
}

DRAMA_MOODS: frozenset[str] = frozenset(
    {
        "kich_tinh",
        "drama",
        "bi_an",
        "mystery",
        "shock_twist",
        "myth_reveal",
        "dramatic_narration",
    }
)
BGM_DRAMA_ALLOW_KEYWORDS: tuple[str, ...] = (
    "drama",
    "dark",
    "tension",
    "suspense",
    "cinematic",
    "mystery",
    "kịch tính",
    "căng thẳng",
    "slow-burn",
    "confession",
    "thriller",
    "ominous",
)
BGM_DRAMA_BLOCK_KEYWORDS: tuple[str, ...] = (
    "pizzicato",
    "plucky",
    "sneaky",
    "quirky",
    "comic",
    "wacky",
    "funny",
    "comedy",
    "happy",
    "upbeat",
    "positive",
    "chill",
    "lofi",
    "lo-fi",
    "funky",
    "vlog",
    "cheerful",
    "whimsical",
    "awkward",
    "cartoon",
    "ukulele",
    "lullaby",
    "sleepy",
    "elevator",
    "playful",
    "upbeat_fun",
    "humorous",
    "silly",
    "bouncy",
    "jazzy",
    "groov",
    "hài hước",
    "vui nhộn",
    "dí dỏm",
    "nhí nhảnh",
    "lén lút",
    "tích cực",
    "tươi sáng",
    "thư giãn",
    "nhẹ nhàng",
)
BGM_STRICT_BLOCK_KEYWORDS = BGM_DRAMA_BLOCK_KEYWORDS
BGMProfile = Literal[
    "energetic_drive",
    "suspense_dark",
    "cinematic_emotional",
    "playful_upbeat",
]
SFX_DRAMA_BLOCK_KEYWORDS: tuple[str, ...] = (
    "cartoon",
    "boing",
    "comedy",
    "funny",
    "laugh",
    "sitcom",
    "horn",
    "honk",
    "slide",
    "whistle",
    "clown",
    "bonk",
    "trombone",
    "trumpet",
    "ba-dum",
    "badum",
    "joke",
    "humorous",
    "comic",
    "scratch",
    "pop",
    "flower",
    "crane",
)
SFX_DRAMA_CLEAN_KEYWORDS: tuple[str, ...] = (
    "deep",
    "bass",
    "drop",
    "boom",
    "whoosh",
    "swoosh",
    "riser",
    "cinematic",
    "hit",
    "sting",
    "tension",
    "reveal",
    "dramatic",
    "sub",
)


class VirallsRenderResult(BaseModel):
    """Kết quả xuất video Viralls (Preview 10s hoặc Final 60fps)."""

    mode: Literal["preview", "final"]
    output_path: Path
    master_audio_path: Path
    storyboard_path: Path | None = None
    width: int
    height: int
    fps: int
    duration_sec: float
    alignment_source: Literal["whisper", "fallback"]
    whisper_fallback_reason: str = ""
    integrated_lufs: float | None = None
    source_cleaned: bool = False
    used_fallback_tts: bool = False
    preflight: PreflightReport | None = None
    cover_9x16_path: Path | None = None
    youtube_3x2_path: Path | None = None
    publish_txt_path: Path | None = None
    publish_kit_path: Path | None = None
    selected_bgm_files: list[str] = Field(default_factory=list)
    selected_sfx_files: list[str] = Field(default_factory=list)
    overlays_used: list[str] = Field(default_factory=list)
    wikimedia_broll_beats: int = 0
    wikimedia_credits: list[dict[str, Any]] = Field(default_factory=list)
    wiki_motions_used: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _is_drama_context(music_mood: str, narrative_tone: str = "") -> bool:
    mood = (music_mood or "").strip().lower()
    tone = (narrative_tone or "").strip().lower()
    if mood in ("hai_huoc", "fun", "comedy", "upbeat", "vui_nhon"):
        return False
    return mood in DRAMA_MOODS or tone in DRAMA_MOODS


def _load_audio_index_entries(index_path: Path) -> dict[str, dict[str, Any]]:
    entries_by_file: dict[str, dict[str, Any]] = {}
    if not index_path.is_file():
        return entries_by_file
    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict) or not item.get("file"):
                    continue
                fname = str(item["file"]).strip().lower()
                entries_by_file[fname] = item
    except Exception:
        pass
    return entries_by_file


def _load_audio_index_map(index_path: Path) -> dict[str, str]:
    meta_map: dict[str, str] = {}
    for fname, item in _load_audio_index_entries(index_path).items():
        tokens = [
            str(item.get("id") or ""),
            str(item.get("title") or ""),
            str(item.get("genre") or ""),
            *(str(m) for m in (item.get("moods") or [])),
            *(str(t) for t in (item.get("tags") or [])),
        ]
        meta_map[fname] = " ".join(tokens).lower()
    return meta_map


def select_viralls_bgm_profile(
    topic_text: str,
    music_mood: str,
    narrative_tone: str = "",
) -> BGMProfile:
    """Chọn hồ sơ nhạc nền theo chủ đề thực tế + giọng điệu (không để nhạc hài vào xe/drama)."""
    mood = (music_mood or "").strip().lower()
    tone = (narrative_tone or "").strip().lower()
    hay = f"{topic_text or ''} {mood} {tone}".lower()

    if mood in ("hai_huoc", "fun", "comedy", "upbeat", "vui_nhon"):
        return "playful_upbeat"
    if any(
        kw in hay
        for kw in (
            "siêu xe",
            "xe ",
            "gt-r",
            "gtr",
            "nissan",
            "ferrari",
            "lamborghini",
            "porsche",
            "koenigsegg",
            "mclaren",
            "động cơ",
            "tốc độ",
            "đường đua",
            "twin-turbo",
            "turbo",
            "mã lực",
            "phonk",
            "thể thao",
            "racing",
            "supercar",
            "hypercar",
            "bugatti",
            "chiron",
            "veyron",
            "mistral",
            "w16",
            "volkswagen",
            "công nghệ",
        )
    ):
        return "energetic_drive"
    if any(
        kw in hay
        for kw in (
            "cảm động",
            "nghị lực",
            "gia đình",
            "cuộc đời",
            "tâm sự",
            "emotional",
            "inspira",
        )
    ):
        return "cinematic_emotional"
    if _is_drama_context(music_mood, narrative_tone) or any(
        kw in hay for kw in ("scandal", "bóc phốt", "bí ẩn", "điều tra", "sự thật", "thảm họa")
    ):
        return "suspense_dark"
    return "suspense_dark"


def _select_profile_bgm_playlist(
    library_dir: Path,
    total_dur: float,
    *,
    profile: BGMProfile,
    freshness_memory: FreshnessMemory | None,
    record_usage: bool,
    preferred_track: str = "auto",
) -> list[Path]:
    """Lọc kho nhạc theo `BGMProfile` + metadata `index.json` hoặc `preferred_track`."""
    pref = (preferred_track or "auto").strip()
    if pref.lower() == "none":
        return []

    music_dir = library_dir / "music"
    if not music_dir.is_dir():
        alt_dir = library_dir.parent / "assets" / "music"
        if alt_dir.is_dir():
            music_dir = alt_dir
        else:
            return []

    index_path = music_dir / "index.json"
    index_entries = _load_audio_index_entries(index_path)
    index_map = _load_audio_index_map(index_path)
    all_files = sorted(
        f for f in music_dir.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS
    )

    if pref and pref.lower() != "auto":
        pref_low = pref.lower()
        pref_name = Path(pref).name.lower()
        explicit = [
            f
            for f in all_files
            if f.name.lower() == pref_name
            or f.stem.lower() == pref_low
            or str(index_entries.get(f.name.lower(), {}).get("id") or "").strip().lower()
            == pref_low
        ]
        if explicit:
            vetted = explicit
        else:
            vetted = []
    else:
        vetted = []

    if vetted:
        pass
    elif profile == "playful_upbeat":
        vetted = [
            f
            for f in all_files
            if any(
                k in f"{f.stem.lower()} {index_map.get(f.name.lower(), '')}"
                for k in (
                    "upbeat",
                    "happy",
                    "fun",
                    "quirky",
                    "vlog",
                    "chill",
                    "positive",
                    "vui nhộn",
                )
            )
        ] or all_files
    else:
        profile_kws: dict[BGMProfile, tuple[str, ...]] = {
            "energetic_drive": (
                "phonk",
                "drive",
                "energetic",
                "pulse",
                "action",
                "sport",
                "synth",
                "rock",
                "fast",
                "epic",
                "drama",
                "tension",
                "kịch tính",
                "căng thẳng",
            ),
            "suspense_dark": BGM_DRAMA_ALLOW_KEYWORDS,
            "cinematic_emotional": (
                "emotional",
                "cinematic",
                "piano",
                "inspiring",
                "drama",
                "slow-burn",
                "tâm trạng",
                "epic",
            ),
            "playful_upbeat": (),
        }
        want_kws = profile_kws.get(profile, BGM_DRAMA_ALLOW_KEYWORDS)
        clean_non_blocked = [
            f
            for f in all_files
            if not any(
                blk in f"{f.stem.lower()} {index_map.get(f.name.lower(), '')}"
                for blk in BGM_STRICT_BLOCK_KEYWORDS
            )
        ]
        matched = [
            f
            for f in clean_non_blocked
            if any(w in f"{f.stem.lower()} {index_map.get(f.name.lower(), '')}" for w in want_kws)
        ]
        if matched:
            # Ưu tiên xếp các bài khớp sâu `profile` lên đầu danh sách trước khi chấm freshness
            matched.sort(
                key=lambda f: (
                    -sum(
                        1
                        for w in want_kws[:6]
                        if w in f"{f.stem.lower()} {index_map.get(f.name.lower(), '')}"
                    )
                )
            )
            vetted = matched
        else:
            vetted = [
                f
                for f in clean_non_blocked
                if any(
                    a in f"{f.stem.lower()} {index_map.get(f.name.lower(), '')}"
                    for a in BGM_DRAMA_ALLOW_KEYWORDS
                )
            ]

    if not vetted:
        return []

    if freshness_memory is not None and (not pref or pref.lower() == "auto"):
        cur_seq = freshness_memory.current_video_seq()
        vetted = _rank_tracks_by_freshness(vetted, freshness_memory, cur_seq)

    playlist: list[Path] = []
    accumulated = 0.0
    needed = max(total_dur + 4.0, 10.0)
    idx = 0
    while accumulated < needed and idx < 40:
        track = vetted[idx % len(vetted)]
        try:
            dur = float(media_duration(track) or 30.0)
        except Exception:
            dur = 30.0
        dur = max(5.0, dur)
        playlist.append(track)
        accumulated += dur if len(playlist) == 1 else max(1.0, dur - 2.0)
        idx += 1

    if freshness_memory is not None and record_usage and playlist:
        seq = freshness_memory.advance_video_seq()
        primary = playlist[0]
        freshness_memory.record_usage(
            "bgm",
            primary.name,
            source="local",
            source_id=primary.stem,
            video_seq=seq,
        )
    return playlist


def _select_drama_bgm_playlist(
    library_dir: Path,
    total_dur: float,
    *,
    freshness_memory: FreshnessMemory | None,
    record_usage: bool,
) -> list[Path]:
    """Tương thích ngược V5.1: ủy quyền sang `_select_profile_bgm_playlist(suspense_dark)`."""
    return _select_profile_bgm_playlist(
        library_dir,
        total_dur,
        profile="suspense_dark",
        freshness_memory=freshness_memory,
        record_usage=record_usage,
    )


def _synthesize_dark_ambient_bgm_wav(total_dur: float, out_wav: Path) -> Path:
    """Tổng hợp lớp nền tối `-28 dB` sạch bằng FFmpeg khi thư viện không có BGM drama đạt chuẩn."""
    dur = max(1.0, float(total_dur))
    fade_out_st = max(0.2, dur - 0.8)
    tmp = out_wav.with_name(f"{out_wav.stem}.ambient.tmp.wav")
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-f",
                "lavfi",
                "-i",
                f"anoisesrc=color=brown:amplitude=0.08:sample_rate={MASTER_SR}:duration={dur:.3f}",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=55:sample_rate={MASTER_SR}:duration={dur:.3f}",
                "-filter_complex",
                (
                    "[0:a]lowpass=f=160,volume=0.8[n];"
                    "[1:a]volume=0.18[s];"
                    "[n][s]amix=inputs=2:normalize=0,"
                    f"volume=-28dB,afade=t=in:st=0:d=0.4,afade=t=out:st={fade_out_st:.3f}:d=0.7,"
                    "aformat=sample_fmts=s16:channel_layouts=stereo"
                ),
                "-ar",
                str(MASTER_SR),
                "-ac",
                str(MASTER_CH),
                "-c:a",
                "pcm_s16le",
                str(tmp),
            ],
            timeout=30.0,
        )
        os.replace(tmp, out_wav)
    finally:
        tmp.unlink(missing_ok=True)
    return out_wav


def _is_clean_drama_sfx(path: Path, sfx_meta: dict[str, str]) -> bool:
    hay = " ".join([path.stem.lower(), sfx_meta.get(path.name.lower(), "")])
    if any(blk in hay for blk in SFX_DRAMA_BLOCK_KEYWORDS):
        return False
    return any(kw in hay for kw in SFX_DRAMA_CLEAN_KEYWORDS)


def _resolve_viralls_sfx_file(
    library_dir: Path,
    query: str,
    *,
    impact_fx: str,
    drama_mode: bool,
    director: AssetDirector | None,
    allow_online_assets: bool,
    index: int,
) -> Path | None:
    sfx_dir = library_dir / "sfx"
    if not sfx_dir.is_dir():
        alt = library_dir.parent / "assets" / "sfx"
        if alt.is_dir():
            sfx_dir = alt
    sfx_meta = _load_audio_index_map(sfx_dir / "index.json") if sfx_dir.is_dir() else {}

    cand: Path | None = None
    if director is not None:
        try:
            resolved = director.resolver.resolve_sfx(query, auto_fetch_online=allow_online_assets)
            if resolved is not None and Path(resolved.path).is_file():
                cand = Path(resolved.path)
        except Exception:
            cand = None
    if cand is None:
        cand = resolve_sfx_file(library_dir, query, index=index)

    if not drama_mode:
        return cand
    if cand is not None and cand.is_file() and _is_clean_drama_sfx(cand, sfx_meta):
        return cand

    if not sfx_dir.is_dir():
        return None
    clean_pool = [
        f
        for f in sorted(sfx_dir.iterdir())
        if f.is_file() and f.suffix.lower() in AUDIO_EXTS and _is_clean_drama_sfx(f, sfx_meta)
    ]
    if not clean_pool:
        return None

    if impact_fx == "punch_zoom_shake":
        pref_kws = ("bass", "drop", "boom", "hit", "sting")
    elif impact_fx == "freeze_red_callout":
        pref_kws = ("sting", "reveal", "dramatic", "riser", "bass")
    else:
        pref_kws = ("swoosh", "whoosh", "riser", "tension")

    preferred = [
        f
        for f in clean_pool
        if any(k in (f.stem.lower() + " " + sfx_meta.get(f.name.lower(), "")) for k in pref_kws)
    ]
    pool = preferred if preferred else clean_pool
    return pool[index % len(pool)]


def _read_wav_stereo_float32(wav_path: Path) -> np.ndarray:
    """Đọc file WAV đã chuẩn hóa 48kHz stereo thành mảng float32 `(N, 2)` trong `[-1, 1]`."""
    with wave.open(str(wav_path), "rb") as wf:
        ch = wf.getnchannels()
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2 or not raw:
        return np.zeros((0, 2), dtype=np.float32)
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch == 1:
        arr = np.column_stack((arr, arr))
    else:
        arr = arr.reshape(-1, ch)[:, :2]
    if sr != MASTER_SR and len(arr) > 1:
        n_out = max(1, int(round(len(arr) * (MASTER_SR / float(sr)))))
        xp = np.linspace(0.0, 1.0, len(arr), dtype=np.float32)
        x = np.linspace(0.0, 1.0, n_out, dtype=np.float32)
        arr = np.column_stack((np.interp(x, xp, arr[:, 0]), np.interp(x, xp, arr[:, 1]))).astype(
            np.float32
        )
    return arr


def _write_stereo_wav_atomic(dest: Path, samples: np.ndarray, *, sr: int = MASTER_SR) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.tmp")
    clipped = np.clip(samples, -0.99, 0.99)
    pcm = (clipped * 32767.0).astype(np.int16)
    try:
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def _has_audio_stream(media_path: Path) -> bool:
    exe = shutil.which("ffprobe") or "ffprobe"
    try:
        pr = subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
        return pr.returncode == 0 and "audio" in (pr.stdout or "").lower()
    except Exception:
        return False


def _extract_source_beat_audio_48k(
    source_path: Path,
    *,
    src_start: float,
    src_end: float,
    speed_factor: float,
    gain: float,
    tmp_wav: Path,
    low_speech_cut: bool = False,
) -> np.ndarray:
    span = max(0.05, src_end - src_start)
    spd = max(0.4, min(2.0, float(speed_factor)))
    tempo = f"atempo=0.5,atempo={spd / 0.5:.4f}" if spd < 0.5 else f"atempo={spd:.4f}"
    if low_speech_cut:
        af = (
            f"{tempo},highpass=f=120,lowpass=f=3800,"
            f"equalizer=f=1400:t=q:w=1.0:g=-14,volume=-32dB,"
            f"aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo"
        )
    else:
        out_dur = max(0.35, span / max(0.25, spd))
        fade_out_st = max(0.15, out_dur - 0.15)
        af = (
            f"{tempo},afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out_st:.3f}:d=0.15,"
            f"volume={gain:.5f},"
            f"aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo"
        )
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-ss",
            f"{src_start:.3f}",
            "-t",
            f"{span:.3f}",
            "-i",
            str(source_path),
            "-vn",
            "-af",
            af,
            "-ar",
            str(MASTER_SR),
            "-ac",
            str(MASTER_CH),
            "-c:a",
            "pcm_s16le",
            str(tmp_wav),
        ],
        timeout=30.0,
    )
    arr = _read_wav_stereo_float32(tmp_wav)
    tmp_wav.unlink(missing_ok=True)
    if not low_speech_cut and len(arr) > 0:
        cur_rms = float(np.sqrt(np.mean(arr * arr)))
        if cur_rms > 1e-4:
            # Chuẩn hóa nhẹ đoạn dẫn chứng mẫu về ~ -15 dBFS RMS để nghe rõ lực
            scale = min(4.0, max(0.35, 0.178 / cur_rms))
            arr = np.clip(arr * scale, -0.95, 0.95).astype(np.float32)
    return arr


def _place_audio(
    canvas: np.ndarray,
    clip: np.ndarray,
    start_sample: int,
    *,
    max_samples: int | None = None,
) -> None:
    if len(clip) == 0 or start_sample >= len(canvas):
        return
    s0 = max(0, start_sample)
    limit = len(canvas) - s0
    if max_samples is not None:
        limit = min(limit, max(0, max_samples))
    take = min(len(clip), limit)
    if take <= 0:
        return
    canvas[s0 : s0 + take] += clip[:take]


def _apply_bgm_envelope(
    bgm: np.ndarray,
    plan: TimeLockPlan,
    *,
    voice_rms: float = 0.0,
    sr: int = MASTER_SR,
) -> np.ndarray:
    """Dynamic BGM: -18 dB dưới giọng TTS, swell -11 dB lúc nghỉ/chốt, -26 dB ở `pause_listen`."""
    n = len(bgm)
    if n == 0:
        return bgm

    # Gain chuẩn: 1.0 = swell (-11 dB dưới giọng); trong giọng TTS = 0.4467 (-18 dB dưới giọng)
    work = bgm
    nonzero_bgm = work[np.abs(work[:, 0]) > 1e-4]
    raw_bgm_rms = (
        float(np.sqrt(np.mean(nonzero_bgm * nonzero_bgm))) if len(nonzero_bgm) > 100 else 0.0
    )
    if voice_rms > 0.002 and raw_bgm_rms > 1e-5:
        target_swell_rms = voice_rms * (10.0 ** (-11.0 / 20.0))
        base_scale = max(0.35, min(6.5, target_swell_rms / raw_bgm_rms))
        work = work * np.float32(base_scale)
        duck_vo = 10.0 ** (-7.0 / 20.0)  # -18 dB dưới giọng đọc
        duck_sfx_ev = 10.0 ** (-13.0 / 20.0)  # -24 dB dưới giọng đọc
        # pause_listen: hạ sâu về <= -26 dB dưới ngưỡng tham chiếu
        pause_floor = min(10.0 ** (-15.0 / 20.0), 0.035 / max(1e-4, raw_bgm_rms * base_scale))
    else:
        duck_vo = 0.45
        duck_sfx_ev = 0.25
        pause_floor = 0.05

    env = np.ones(n, dtype=np.float32)

    for beat in plan.beats:
        b_s = max(0, int(round(beat.timeline_start * sr)))
        b_e = min(n, int(round(beat.timeline_end * sr)))
        if b_e <= b_s:
            continue

        if beat.orig_audio_mode == "pause_listen":
            env[b_s:b_e] = np.minimum(env[b_s:b_e], pause_floor)
        elif beat.evidence_mode == "sfx_evidence":
            env[b_s:b_e] = np.minimum(env[b_s:b_e], duck_sfx_ev)
        elif beat.voice_wav_path is not None:
            v_end = min(b_e, b_s + int(round(max(0.2, beat.voice_dur_sec) * sr)))
            env[b_s:v_end] = np.minimum(env[b_s:v_end], duck_vo)

        # Silence Drop 0.28s ngay trước beat intensity == 5
        if beat.intensity == 5 and beat.timeline_start >= 0.30:
            drop_s = max(0, int(round((beat.timeline_start - SILENCE_DROP_S) * sr)))
            if b_s > drop_s:
                env[drop_s:b_s] = np.minimum(env[drop_s:b_s], 0.04)

    # Làm mượt đường bao 40ms chống bật tiếng
    win = max(1, int(round(0.04 * sr)))
    if n > win:
        kernel = np.ones(win, dtype=np.float32) / float(win)
        env = np.convolve(env, kernel, mode="same")
    return work * env[:, None]


def build_viralls_master_audio(
    plan: TimeLockPlan,
    source_path: Path,
    build_dir: Path,
    *,
    music_mood: str = "kich_tinh",
    bgm_track: str = "auto",
    narrative_tone: str = "",
    topic_text: str = "",
    library_dir: Path | None = None,
    workspace_dir: Path | None = None,
    allow_online_assets: bool = False,
    record_bgm_usage: bool = False,
    mute_source_on_vo: bool = True,
    shot_audio_tags: dict[str, str] | None = None,
    audit_out: dict[str, list[str]] | None = None,
) -> tuple[Path, Path, float | None]:
    """Dựng `viralls_voice_full.wav` + trộn OrigAudio/SFX/BGM (-14 LUFS) -> `master_audio`."""
    bdir = Path(build_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    total_dur = max(0.5, float(plan.total_duration_sec))
    n_total = int(round(total_dur * MASTER_SR))
    drama_mode = _is_drama_context(music_mood, narrative_tone)
    selected_bgm_files: list[str] = []
    selected_sfx_files: list[str] = []

    voice_buf = np.zeros((n_total, 2), dtype=np.float32)
    voice_masks = np.zeros(n_total, dtype=bool)
    for beat in plan.beats:
        if beat.voice_wav_path is None or not Path(beat.voice_wav_path).is_file():
            continue
        clip = _read_wav_stereo_float32(Path(beat.voice_wav_path))
        s0 = int(round(beat.timeline_start * MASTER_SR))
        max_n = int(round(beat.duration_sec * MASTER_SR))
        _place_audio(voice_buf, clip, s0, max_samples=max_n)
        v_len = min(len(clip), max_n, max(0, n_total - s0))
        if v_len > 0:
            voice_masks[max(0, s0) : max(0, s0) + v_len] = True

    active_voice_mask = voice_masks & (np.abs(voice_buf[:, 0]) > 0.005)
    nonzero_v = (
        voice_buf[active_voice_mask]
        if np.any(active_voice_mask)
        else np.zeros((0, 2), dtype=np.float32)
    )
    voice_rms = float(np.sqrt(np.mean(nonzero_v * nonzero_v))) if len(nonzero_v) > 200 else 0.0

    voice_full_wav = bdir / "viralls_voice_full.wav"
    _write_stereo_wav_atomic(voice_full_wav, voice_buf)

    orig_buf = np.zeros((n_total, 2), dtype=np.float32)
    if source_path.is_file() and _has_audio_stream(source_path):
        for beat in plan.beats:
            if beat.orig_audio_mode == "mute":
                continue
            has_vo = beat.voice_wav_path is not None or bool((beat.voice or "").strip())
            if mute_source_on_vo and beat.orig_audio_mode != "pause_listen" and has_vo:
                continue
            is_pause = beat.orig_audio_mode == "pause_listen"
            if is_pause and mute_source_on_vo and shot_audio_tags:
                beat_sids = list(beat.shot_ids or []) or [
                    c.shot_id for c in (beat.shot_clips or []) if c.shot_id
                ]
                if any(
                    shot_audio_tags.get(str(sid).upper()) not in (None, "clean_action")
                    for sid in beat_sids
                ):
                    continue
            gain = 1.0 if is_pause else 0.0251  # -32 dB nền môi trường
            tmp_orig = bdir / f"orig_{beat.beat_id}.wav"
            try:
                clips = list(beat.shot_clips or [])
                if clips:
                    t_cur = beat.timeline_start
                    for clip_obj in clips:
                        sub_clip = _extract_source_beat_audio_48k(
                            source_path,
                            src_start=clip_obj.src_start,
                            src_end=clip_obj.src_end,
                            speed_factor=clip_obj.speed_factor,
                            gain=gain,
                            tmp_wav=tmp_orig,
                            low_speech_cut=not is_pause,
                        )
                        _place_audio(
                            orig_buf,
                            sub_clip,
                            int(round(t_cur * MASTER_SR)),
                            max_samples=int(round(clip_obj.timeline_dur * MASTER_SR)),
                        )
                        t_cur += clip_obj.timeline_dur
                else:
                    clip = _extract_source_beat_audio_48k(
                        source_path,
                        src_start=beat.eff_src_start,
                        src_end=beat.eff_src_end,
                        speed_factor=beat.speed_factor,
                        gain=gain,
                        tmp_wav=tmp_orig,
                        low_speech_cut=not is_pause,
                    )
                    s0 = int(round(beat.timeline_start * MASTER_SR))
                    max_n = int(round(beat.duration_sec * MASTER_SR))
                    _place_audio(orig_buf, clip, s0, max_samples=max_n)
            except Exception as exc:
                logger.warning("Không trích được âm gốc ở beat %s: %s", beat.beat_id, exc)
                tmp_orig.unlink(missing_ok=True)

    # SFX qua AssetDirector + lọc cứng sạch mood drama + sfx_evidence + Soft Whoosh chuyển hồi
    sfx_buf = np.zeros((n_total, 2), dtype=np.float32)
    lib = Path(library_dir) if library_dir is not None else load_settings().library_dir
    ws = Path(workspace_dir) if workspace_dir is not None else load_settings().workspace_dir
    director: AssetDirector | None = None
    try:
        director = AssetDirector(lib, ws, engine="viralls")
    except Exception:
        director = None

    for idx, beat in enumerate(plan.beats):
        is_sfx_ev = beat.evidence_mode == "sfx_evidence"
        if not is_sfx_ev and drama_mode and not (beat.intensity >= 4 and beat.impact_fx != "none"):
            continue
        q = (beat.sfx_query or "").strip()
        if is_sfx_ev and not q:
            q = "engine whoosh impact"
        elif not q and beat.impact_fx in STRONG_IMPACT_FX:
            q = "impact" if beat.impact_fx == "punch_zoom_shake" else "whoosh"
        if not q:
            continue
        sfx_src = _resolve_viralls_sfx_file(
            lib,
            q,
            impact_fx=beat.impact_fx,
            drama_mode=drama_mode,
            director=director,
            allow_online_assets=allow_online_assets,
            index=idx,
        )
        if sfx_src is None or not sfx_src.is_file():
            continue
        sfx_wav = bdir / f"sfx_{beat.beat_id}.wav"
        try:
            max_sfx_d = min(2.0, max(0.75, beat.duration_sec - 0.1)) if is_sfx_ev else 0.75
            gain_sfx = 0.72 if is_sfx_ev else 0.36
            prepare_core_sfx_clip(sfx_src, sfx_wav, max_dur_s=max_sfx_d)
            sfx_arr = _read_wav_stereo_float32(sfx_wav) * gain_sfx
            trigger_t = (
                beat.timeline_start + 0.05
                if is_sfx_ev
                else beat.timeline_start + beat.duration_sec * float(beat.impact_offset_ratio)
            )
            _place_audio(sfx_buf, sfx_arr, int(round(trigger_t * MASTER_SR)))
            selected_sfx_files.append(sfx_src.name)
        except Exception as exc:
            logger.warning("Bỏ qua SFX %s: %s", sfx_src.name, exc)
        finally:
            sfx_wav.unlink(missing_ok=True)

    # Soft Whoosh (-16 dB) tại tối đa 2 mốc chuyển hồi chính (Hồi 1->2, Hồi 2->3) cho bài >=4 beat
    if len(plan.beats) >= 4:
        act_bounds: list[tuple[int, float]] = []
        seen_t: set[int] = set()
        for bi in range(1, len(plan.beats)):
            prev_r = plan.beats[bi - 1].beat_role
            curr_r = plan.beats[bi].beat_role
            if prev_r in ("hook", "setup") and curr_r not in ("hook", "setup") and 1 not in seen_t:
                seen_t.add(1)
                act_bounds.append((bi, plan.beats[bi].timeline_start))
            elif (
                prev_r in ("build", "tension", "evidence", "reaction")
                and curr_r in ("twist", "impact", "payoff", "outro")
                and 2 not in seen_t
            ):
                seen_t.add(2)
                act_bounds.append((bi, plan.beats[bi].timeline_start))
        for b_idx, trans_t in act_bounds[:2]:
            whoosh_src = _resolve_viralls_sfx_file(
                lib,
                "whoosh",
                impact_fx="slow_push_in",
                drama_mode=drama_mode,
                director=director,
                allow_online_assets=allow_online_assets,
                index=b_idx,
            )
            if whoosh_src is not None and whoosh_src.is_file():
                w_wav = bdir / f"sfx_act_{b_idx}.wav"
                try:
                    prepare_core_sfx_clip(whoosh_src, w_wav, max_dur_s=0.45)
                    w_arr = _read_wav_stereo_float32(w_wav) * 0.158  # ~ -16 dB
                    _place_audio(sfx_buf, w_arr, int(round(max(0.0, trans_t - 0.12) * MASTER_SR)))
                except Exception:
                    pass
                finally:
                    w_wav.unlink(missing_ok=True)

    # BGM thông minh theo chủ đề + `pick_music_start` + dynamic ducking/swell
    bgm_buf = np.zeros((n_total, 2), dtype=np.float32)
    eff_topic = topic_text or " ".join(b.voice for b in plan.beats if b.voice)
    bgm_profile = select_viralls_bgm_profile(eff_topic, music_mood, narrative_tone)
    bgm_start_sec = 0.0
    bgm_wav = bdir / "viralls_bgm.wav"
    try:
        mem = FreshnessMemory(ws / "asset_usage.json")
        has_music_root = (lib / "music").is_dir() or (lib.parent / "assets" / "music").is_dir()
        playlist = (
            []
            if (bgm_track or "").strip().lower() == "none"
            else _select_profile_bgm_playlist(
                lib,
                total_dur,
                profile=bgm_profile,
                freshness_memory=mem,
                record_usage=record_bgm_usage,
                preferred_track=bgm_track,
            )
        )
        bgm_meta_items: list[dict[str, Any]] = []
        if playlist:
            selected_bgm_files.extend(dict.fromkeys(p.name for p in playlist))
            idx_map = _load_audio_index_entries(lib / "music" / "index.json")
            for p in dict.fromkeys(playlist):
                meta_row = idx_map.get(p.name.lower())
                if meta_row:
                    bgm_meta_items.append(
                        {
                            "file": p.name,
                            "title": meta_row.get("title", ""),
                            "moods": meta_row.get("moods", []),
                            "tags": meta_row.get("tags", []),
                        }
                    )
            try:
                from hbt.pipeline.audio import pick_music_start

                bgm_start_sec = max(0.0, float(pick_music_start(playlist[0], total_dur)))
            except Exception:
                bgm_start_sec = 0.0
            built_bgm = render_smart_bgm_wav(playlist, total_dur, bgm_wav)
        elif (bgm_track or "").strip().lower() != "none" and has_music_root:
            built_bgm = _synthesize_dark_ambient_bgm_wav(total_dur, bgm_wav)
            selected_bgm_files.append("__ffmpeg_dark_ambient__")
        else:
            built_bgm = None

        if built_bgm is not None and built_bgm.is_file():
            raw_bgm = _read_wav_stereo_float32(built_bgm)
            if len(raw_bgm) >= n_total:
                bgm_buf = _apply_bgm_envelope(raw_bgm[:n_total], plan, voice_rms=voice_rms)
            elif len(raw_bgm) > 0:
                padded = np.zeros((n_total, 2), dtype=np.float32)
                padded[: len(raw_bgm)] = raw_bgm
                bgm_buf = _apply_bgm_envelope(padded, plan, voice_rms=voice_rms)
    except Exception as exc:
        logger.warning("Không dựng được BGM Viralls (%s), tiếp tục không BGM", exc)

    if audit_out is not None:
        audit_out["bgm"] = selected_bgm_files
        audit_out["sfx"] = selected_sfx_files
        audit_out["bgm_profile"] = [bgm_profile]
        audit_out["bgm_start_sec"] = [f"{bgm_start_sec:.2f}"]
        audit_out["bgm_meta"] = [json.dumps(m, ensure_ascii=False) for m in bgm_meta_items]
        if voice_rms > 0.002 and np.any(active_voice_mask):
            bgm_on_vo = bgm_buf[active_voice_mask]
            bgm_vo_rms = float(np.sqrt(np.mean(bgm_on_vo * bgm_on_vo))) if len(bgm_on_vo) else 0.0
            diff_db = round(20.0 * np.log10(max(1e-6, bgm_vo_rms) / voice_rms), 2)
            audit_out["bgm_vs_voice_db"] = [f"{diff_db:.2f}"]

    raw_mix = voice_buf + orig_buf + sfx_buf + bgm_buf
    peak = float(np.max(np.abs(raw_mix))) if len(raw_mix) else 0.0
    if peak > 0.96:
        raw_mix = raw_mix * (0.96 / peak)

    raw_mix_wav = bdir / "viralls_raw_mix.wav"
    _write_stereo_wav_atomic(raw_mix_wav, raw_mix)

    master_wav = bdir / "viralls_master_audio.wav"
    stats = measure_loudness_lufs(raw_mix_wav)
    if stats is not None and -60.0 < stats.get("input_i", -99.0) < 0.0:
        ln_filter = (
            f"loudnorm=I=-14:TP=-1.5:LRA=11:"
            f"measured_I={stats['input_i']:.2f}:"
            f"measured_TP={stats['input_tp']:.2f}:"
            f"measured_LRA={stats['input_lra']:.2f}:"
            f"measured_thresh={stats['input_thresh']:.2f}:"
            f"offset={stats['target_offset']:.2f}:linear=true"
        )
    else:
        ln_filter = "loudnorm=I=-14:TP=-1.5:LRA=11"

    tmp_master = master_wav.with_name(f"{master_wav.name}.tmp.wav")
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(raw_mix_wav),
                "-af",
                (
                    f"{ln_filter},aresample=48000,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad,atrim=0:{total_dur:.6f}"
                ),
                "-ar",
                str(MASTER_SR),
                "-ac",
                str(MASTER_CH),
                "-c:a",
                "pcm_s16le",
                str(tmp_master),
            ],
            timeout=60.0,
        )
        os.replace(tmp_master, master_wav)
    finally:
        tmp_master.unlink(missing_ok=True)

    final_stats = measure_loudness_lufs(master_wav)
    lufs_val = round(float(final_stats["input_i"]), 2) if final_stats else None
    return voice_full_wav, master_wav, lufs_val


MIN_KARAOKE_WORD_DUR_S = 0.15


def _sanitize_beat_karaoke_words(
    beat: Any,
    items: Sequence[tuple[str, float, float, float, bool]],
    *,
    min_start_floor: float = 0.0,
) -> list[KaraokeWord]:
    """Khóa mọi từ của 1 beat nằm gọn trong `[beat_start, beat_end]` với `dur >= 0.15s`."""
    if not items:
        return []
    b_start = max(float(beat.timeline_start), float(min_start_floor))
    b_end = max(b_start + 0.10, float(beat.timeline_end) - 0.02)
    avail = max(0.08, b_end - b_start)
    n = len(items)
    target_min_dur = min(MIN_KARAOKE_WORD_DUR_S, avail / max(1, n))

    weights = [max(0.2, float(it[3])) for it in items]
    total_w = sum(weights) or 1.0

    # Nếu Whisper dồn/rớt chữ (< target_min_dur hoặc đảo thứ tự) -> trải theo trọng số
    clamped: list[tuple[float, float]] = []
    needs_rebalance = False
    prev_e = b_start
    for _disp, st, et, _w, _brk in items:
        c_st = max(b_start, min(b_end - target_min_dur, float(st)))
        if c_st < prev_e - 0.02:
            needs_rebalance = True
            break
        c_st = max(prev_e, c_st)
        c_et = max(c_st + target_min_dur, min(b_end, float(et)))
        if (c_et - c_st) < target_min_dur - 1e-4 or c_et > b_end + 1e-4:
            needs_rebalance = True
            break
        clamped.append((c_st, c_et))
        prev_e = c_et

    if not needs_rebalance and len(clamped) == n:
        return [
            KaraokeWord(
                text=disp,
                start_s=round(st_i, 3),
                end_s=round(et_i, 3),
                chunk_break=brk,
            )
            for (disp, _s, _e, _w, brk), (st_i, et_i) in zip(items, clamped, strict=True)
        ]

    # Trải mượt toàn bộ từ của beat trong vùng thoại bảo đảm >= 0.15s/từ
    desired_span = max(
        n * target_min_dur,
        min(avail, max(float(getattr(beat, "voice_dur_sec", 0.0) or 0.0), avail * 0.90)),
    )
    extra = max(0.0, desired_span - n * target_min_dur)
    t_cur = b_start
    out: list[KaraokeWord] = []
    for idx, (disp, _s, _e, w_val, brk) in enumerate(items):
        dur = target_min_dur + extra * (max(0.2, float(w_val)) / total_w)
        if idx == n - 1:
            end_t = min(b_end, max(t_cur + target_min_dur, t_cur + dur))
        else:
            rem_min = (n - idx - 1) * target_min_dur
            end_t = min(b_end - rem_min, t_cur + dur)
            end_t = max(t_cur + target_min_dur, end_t)
        out.append(
            KaraokeWord(
                text=disp,
                start_s=round(t_cur, 3),
                end_s=round(end_t, 3),
                chunk_break=brk,
            )
        )
        t_cur = end_t
    return out


def _fallback_syllable_karaoke(plan: TimeLockPlan) -> list[KaraokeWord]:
    words: list[KaraokeWord] = []
    prev_end = 0.0
    for beat in plan.beats:
        if beat.orig_audio_mode == "pause_listen" or not beat.voice.strip():
            continue
        clean = normalize_postv_voice(strip_voice_noise(beat.voice))
        toks = parse_voice(clean)
        if not toks:
            continue
        weights = [max(0.2, token_weight(t)) for t in toks]
        total_w = sum(weights) or 1.0
        span = max(0.35, min(beat.duration_sec - 0.04, beat.voice_dur_sec or beat.duration_sec))
        t_cur = beat.timeline_start
        raw_items: list[tuple[str, float, float, float, bool]] = []
        for tok, w in zip(toks, weights, strict=True):
            dur = span * (w / total_w)
            disp = clean_display_token(tok["disp"]).strip()
            if disp:
                raw_items.append((disp, t_cur, t_cur + dur, w, bool(tok.get("chunk_start"))))
            t_cur += dur
        beat_words = _sanitize_beat_karaoke_words(beat, raw_items, min_start_floor=prev_end)
        if beat_words:
            prev_end = beat_words[-1].end_s
            words.extend(beat_words)
    return words


def align_viralls_karaoke(
    plan: TimeLockPlan,
    voice_full_wav: Path,
    build_dir: Path,
    *,
    require_whisper: bool = False,
    whisper_model: str = "auto",
) -> tuple[list[KaraokePhrase], Literal["whisper", "fallback"], str]:
    """Căn chữ Karaoke bằng `whisper_alignment` (không `initial_prompt`, có cache SHA-256)."""
    bdir = Path(build_dir)
    cache_file = bdir / "viralls_timing.json"

    speaking_beats: list[tuple[int, Any, list[dict[str, Any]]]] = []
    all_tokens: list[dict[str, Any]] = []
    dense_scene_of: list[int] = []
    for beat in plan.beats:
        if beat.orig_audio_mode == "pause_listen" or not beat.voice.strip():
            continue
        clean = normalize_postv_voice(strip_voice_noise(beat.voice))
        toks = parse_voice(clean)
        if not toks:
            continue
        s_idx = len(speaking_beats)
        speaking_beats.append((s_idx, beat, toks))
        all_tokens.extend(toks)
        dense_scene_of.extend([s_idx] * len(toks))

    if not all_tokens:
        return [], "whisper" if not require_whisper else "whisper", ""

    h = hashlib.sha256()
    if voice_full_wav.is_file():
        h.update(voice_full_wav.read_bytes())
    h.update("|".join(b.voice for _, b, _ in speaking_beats).encode("utf-8"))
    h.update(b"|v55_karaoke_cov1")
    cache_key = h.hexdigest()

    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached.get("cache_key") == cache_key:
                src_method = cached.get("alignment_source", "fallback")
                if not (require_whisper and src_method != "whisper"):
                    words = [KaraokeWord(**w) for w in cached.get("words", [])]
                    return (
                        group_karaoke_phrases(words),
                        src_method,  # type: ignore[return-value]
                        str(cached.get("whisper_fallback_reason") or ""),
                    )
        except Exception:
            pass

    settings = load_settings()
    words_out: list[KaraokeWord] = []
    method: Literal["whisper", "fallback"] = "fallback"
    reason = ""

    try:
        cfg = WhisperConfig(
            model=effective_model(whisper_model, settings.whisper_model),
            device=settings.whisper_device,
            timeout=120.0,
            models_dir=settings.models_dir,
        )
        aligned = whisper_alignment(
            all_tokens,
            dense_scene_of,
            voice_full_wav,
            cfg,
            lambda m: logger.info("[viralls-whisper] %s", m),
        )
        if len(aligned.times) != len(all_tokens):
            raise WhisperFailed("Số mốc Whisper không khớp số token")

        grouped_raw: dict[int, list[tuple[str, float, float, float, bool]]] = {}
        for tok, s_idx, (st, et) in zip(all_tokens, dense_scene_of, aligned.times, strict=True):
            disp = clean_display_token(tok["disp"]).strip()
            if not disp:
                continue
            wt = max(0.2, token_weight(tok))
            is_brk = bool(tok.get("chunk_start"))
            grouped_raw.setdefault(s_idx, []).append((disp, float(st), float(et), wt, is_brk))
        prev_end = 0.0
        for s_idx, beat, _ in speaking_beats:
            beat_words = _sanitize_beat_karaoke_words(
                beat, grouped_raw.get(s_idx, ()), min_start_floor=prev_end
            )
            if beat_words:
                prev_end = beat_words[-1].end_s
                words_out.extend(beat_words)
        method = "whisper"
    except (WhisperFailed, RuntimeError, ImportError, OSError) as exc:
        if require_whisper:
            raise RuntimeError(f"Whisper alignment thất bại (require_whisper=True): {exc}") from exc
        reason = str(exc)
        logger.warning("Whisper Viralls fallback sang trọng số âm tiết: %s", exc)
        words_out = _fallback_syllable_karaoke(plan)
        method = "fallback"

    payload = {
        "cache_key": cache_key,
        "alignment_source": method,
        "whisper_fallback_reason": reason,
        "words": [
            {
                "text": w.text,
                "start_s": w.start_s,
                "end_s": w.end_s,
                "phrase_idx": w.phrase_idx,
                "chunk_break": w.chunk_break,
            }
            for w in words_out
        ],
    }
    cache_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return group_karaoke_phrases(words_out), method, reason


def _prepare_normalized_outro(
    brand_dir: Path,
    library_dir: Path,
    build_dir: Path,
    *,
    fps: int,
) -> Path | None:
    outro_dir = Path(brand_dir) / "outro"
    outro_clip = outro_dir / "outro_4s_60fps.mp4" if fps >= 55 else outro_dir / "outro_4s_50fps.mp4"
    if not outro_clip.is_file():
        outro_clip = outro_dir / "outro_4s_60fps.mp4"
    if not outro_clip.is_file():
        return None

    outro_wav = build_dir / "outro_voice_norm.wav"
    outro_voice = Path(library_dir) / "outro" / "voice.wav"
    build_outro_audio(outro_voice if outro_voice.is_file() else None, outro_wav, build_dir)

    outro_ln_wav = build_dir / "outro_voice_ln48k.wav"
    outro_norm_mp4 = build_dir / "outro_norm_60fps.mp4"
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(outro_wav),
                "-af",
                (
                    "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
                    "aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=0:4.000"
                ),
                "-ar",
                "48000",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(outro_ln_wav),
            ],
            timeout=30.0,
        )
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-threads",
                "1",
                "-i",
                str(outro_clip),
                "-i",
                str(outro_ln_wav),
                "-vf",
                f"scale=1080:1920:flags=bilinear,fps={fps},format=yuv420p",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-threads",
                "2",
                "-x264-params",
                "threads=2:lookahead_threads=1:sync-lookahead=0:rc-lookahead=10",
                "-max_muxing_queue_size",
                "128",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-video_track_timescale",
                "60000",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-shortest",
                str(outro_norm_mp4),
            ],
            timeout=60.0,
        )
    finally:
        outro_ln_wav.unlink(missing_ok=True)
    return outro_norm_mp4


def render_viralls(
    project: VirallsProject,
    project_dir: Path,
    *,
    mode: Literal["preview", "final"] = "final",
    voice_provider: VoiceProvider | None = None,
    library_dir: Path | None = None,
    workspace_dir: Path | None = None,
    brand_dir: Path | None = None,
    models_dir: Path | None = None,
    require_whisper: bool = False,
    strict_tts: bool = False,
    keep_source: bool = False,
    allow_online_assets: bool = False,
    source_path_override: Path | None = None,
    generate_packaging: bool = True,
    on_progress: Callable[[float, str, str], None] | None = None,
    cancel_token: Any | None = None,
) -> VirallsRenderResult:
    """Pipeline hoàn chỉnh Viralls: TTS TimeLock -> Preflight -> Audio -> 60fps/30fps Render."""

    def _check_cancel() -> None:
        if cancel_token is not None:
            cancel_token.check()

    def _notify(pct: float, stage: str, msg: str) -> None:
        if on_progress is not None:
            on_progress(pct, stage, msg)

    _check_cancel()
    _notify(2.0, "TTS", "Đang chuẩn bị dữ liệu dựng Viralls...")

    pdir = Path(project_dir)
    build_dir = pdir / "build"
    renders_dir = pdir / "renders"
    build_dir.mkdir(parents=True, exist_ok=True)
    renders_dir.mkdir(parents=True, exist_ok=True)

    src_path = Path(source_path_override) if source_path_override else (build_dir / "source.mp4")
    if not src_path.is_file():
        raise FileNotFoundError(f"Không tìm thấy video nguồn tại {src_path}")

    settings = load_settings()
    lib = Path(library_dir) if library_dir is not None else settings.library_dir
    ws = Path(workspace_dir) if workspace_dir is not None else settings.workspace_dir
    bdir = Path(brand_dir) if brand_dir is not None else BRAND_DIR
    mdir = Path(models_dir) if models_dir is not None else settings.models_dir

    src_info = probe_media_info(src_path)
    src_dur = src_info.duration_s if src_info.duration_s > 0.0 else project.source.duration_sec
    src_aspect_val = (
        (float(src_info.width) / float(src_info.height))
        if src_info.width and src_info.height
        else None
    )
    eff_mode = project.style.narrative_mode or default_narrative_mode_for_tone(
        project.style.narrative_tone
    )
    banned_u = {str(x).strip().upper() for x in project.source.banned_shot_ids}
    has_clean_shots = any(s.shot_id.upper() not in banned_u for s in project.source.shots)
    lock_source_only = should_lock_source_video_only(
        source_duration_sec=src_dur,
        src_aspect=src_aspect_val,
        narrative_mode=eff_mode,
        original_duration_sec=project.source.original_duration_sec,
        selected_story_chapter=project.source.selected_story_chapter,
    ) and (has_clean_shots or not project.source.shots)

    if lock_source_only and any(b.visual_source == "wikimedia_photo" for b in project.beats):
        project = project.model_copy(
            update={
                "beats": [
                    b.model_copy(update={"visual_source": "source_video", "broll_image_path": None})
                    if b.visual_source == "wikimedia_photo"
                    else b
                    for b in project.beats
                ]
            }
        )

    # 0.5 Giải quyết Hybrid B-Roll Wikimedia Commons nếu có beat yêu cầu mà chưa có ảnh cục bộ
    if not lock_source_only and any(
        b.visual_source == "wikimedia_photo"
        and not (b.broll_image_path and Path(b.broll_image_path).is_file())
        for b in project.beats
    ):
        if allow_online_assets:
            try:
                resolved_beats, resolved_credits = resolve_viralls_wikimedia_broll(
                    project.beats,
                    lib,
                    source_path=src_path,
                    shots=project.source.shots,
                )
                project = project.model_copy(
                    update={"beats": resolved_beats, "wikimedia_credits": resolved_credits}
                )
            except Exception as exc:
                logger.warning("Tải Hybrid B-Roll Wikimedia thất bại (%s) — giữ cảnh gốc", exc)
        else:
            fallback_beats = [
                b.model_copy(update={"visual_source": "source_video"})
                if b.visual_source == "wikimedia_photo"
                and not (b.broll_image_path and Path(b.broll_image_path).is_file())
                else b
                for b in project.beats
            ]
            project = project.model_copy(update={"beats": fallback_beats})

    # 1. VieNeu-TTS từng beat + Audio-Video Time Lock
    _check_cancel()
    _notify(8.0, "TTS", "Đang sinh giọng đọc VieNeu-TTS từng beat...")
    tts_res, used_fallback_tts = synthesize_viralls_beats(
        project.beats,
        build_dir / "tts",
        voice_id=project.style.voice_id,
        voice_speed=project.style.voice_speed,
        voice_provider=voice_provider,
        models_dir=mdir,
        allow_fallback=not strict_tts,
        strict_tts=strict_tts,
    )
    _check_cancel()
    _notify(18.0, "Time-Lock", "Đang khóa nhịp Audio-Video Time Lock...")
    voice_durations = {bid: dur for bid, (_p, dur) in tts_res.items()}
    voice_wavs = {bid: p for bid, (p, _d) in tts_res.items()}
    if (
        allow_online_assets
        and not lock_source_only
        and any(
            b.orig_audio_mode != "pause_listen" and (b.voice or "").strip() for b in project.beats
        )
    ):
        try:
            b_updated, extra_credits = resolve_secondary_wikimedia_for_long_beats(
                project.beats,
                voice_durations,
                lib,
                source_path=src_path,
                shots=project.source.shots,
                banned_shot_ids=project.source.banned_shot_ids,
            )
            if extra_credits:
                merged_credits = list(project.wikimedia_credits or [])
                seen_cr_urls = {(c.beat_id, c.url) for c in merged_credits}
                for ec in extra_credits:
                    if (ec.beat_id, ec.url) not in seen_cr_urls:
                        merged_credits.append(ec)
                        seen_cr_urls.add((ec.beat_id, ec.url))
                project = project.model_copy(
                    update={"beats": b_updated, "wikimedia_credits": merged_credits}
                )
        except Exception as exc:
            logger.warning("Bổ sung ảnh Wikimedia cho beat dài thất bại (%s)", exc)
    plan = build_timelock_plan(
        project.beats,
        src_dur,
        voice_durations,
        voice_wavs=voice_wavs,
        voice_speed=project.style.voice_speed,
        voice_id=project.style.voice_id,
        used_fallback_tts=used_fallback_tts,
        shots=project.source.shots,
        banned_shot_ids=project.source.banned_shot_ids,
        selected_segments=project.source.selected_segments,
    )

    # 2. Preflight Gate & Storyboard 1 trang
    _check_cancel()
    _notify(26.0, "Preflight", "Đang kiểm định PreflightGate & dựng Storyboard...")
    preflight = run_viralls_preflight(project, src_path, plan, out_dir=pdir)
    if not preflight.ok:
        err_msgs = "; ".join(
            f"[{i.code}] {i.message}" for i in preflight.issues if i.level == "error"
        )
        raise ValueError(f"VirallsPreflightGate chặn xuất: {err_msgs}")

    # 3. Unified Audio Director (-14 LUFS) + Whisper Karaoke
    _check_cancel()
    _notify(36.0, "Whisper", "Đang trộn âm -14 LUFS & căn chỉnh phụ đề Whisper...")
    is_preview = mode == "preview"
    topic_str = " ".join(
        [
            project.style.headline_text or "",
            project.source.original_title or "",
            " ".join(b.voice for b in project.beats if b.voice),
        ]
    )
    audio_audit: dict[str, list[str]] = {}
    shot_audio_tags = {
        s.shot_id.upper(): s.audio_tag
        for s in (project.source.shots or ())
        if s.audio_tag is not None
    }
    voice_full_wav, master_wav, lufs_val = build_viralls_master_audio(
        plan,
        src_path,
        build_dir,
        music_mood=project.style.music_mood,
        bgm_track=project.style.bgm_track,
        narrative_tone=project.style.narrative_tone,
        topic_text=topic_str,
        library_dir=lib,
        workspace_dir=ws,
        allow_online_assets=allow_online_assets,
        record_bgm_usage=not is_preview,
        mute_source_on_vo=project.style.mute_source_on_vo,
        shot_audio_tags=shot_audio_tags,
        audit_out=audio_audit,
    )
    phrases, align_src, align_reason = align_viralls_karaoke(
        plan,
        voice_full_wav,
        build_dir,
        require_whisper=require_whisper,
    )

    # 4. Render Video Stream (NumPy + Pillow -> libx264 clamp)
    _check_cancel()
    _notify(52.0, "Render", f"Đang dựng khung hình {mode} ({30 if is_preview else 60}fps)...")
    out_w, out_h, fps = (540, 960, 30) if is_preview else (1080, 1920, 60)
    max_dur = 10.0 if is_preview else None
    raw_video_mp4 = build_dir / f"video_only_{mode}.mp4"
    overlays_used: list[str] = []
    wiki_motions_used: list[str] = []
    render_viralls_video_stream(
        plan,
        src_path,
        project.style,
        raw_video_mp4,
        width=out_w,
        height=out_h,
        fps=fps,
        karaoke_phrases=phrases,
        max_duration_sec=max_dur,
        brand_dir=bdir,
        topic_text=topic_str,
        overlays_used_out=overlays_used,
        wiki_motions_used_out=wiki_motions_used,
    )

    # 5. Mux Video + Master Audio (-c:v copy) + Outro (nếu Final & include_outro)
    _check_cancel()
    _notify(80.0, "Render", "Đang ghép âm thanh 48kHz & Outro...")
    body_dur = min(plan.total_duration_sec, 10.0) if is_preview else plan.total_duration_sec
    muxed_body = build_dir / f"body_muxed_{mode}.mp4"
    run_ffmpeg_low_prio(
        [
            *FFMPEG_RESOURCE_CLAMP,
            "-i",
            str(raw_video_mp4),
            "-i",
            str(master_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-af",
            f"aresample=48000,apad,atrim=0:{body_dur:.6f}",
            "-movflags",
            "+faststart",
            str(muxed_body),
        ],
        timeout=90.0,
    )

    final_out = renders_dir / ("preview_10s.mp4" if is_preview else "final.mp4")
    tmp_final = final_out.with_name(f"{final_out.stem}.tmp.mp4")
    outro_norm: Path | None = None
    if not is_preview and project.style.include_outro:
        outro_norm = _prepare_normalized_outro(bdir, lib, build_dir, fps=fps)

    try:
        if outro_norm is not None and outro_norm.is_file():
            concat_txt = build_dir / "concat_outro.txt"
            line_main = f"file '{muxed_body.resolve().as_posix()}'"
            line_outro = f"file '{outro_norm.resolve().as_posix()}'"
            concat_txt.write_text(f"{line_main}\n{line_outro}\n", encoding="utf-8")
            run_ffmpeg_low_prio(
                [
                    *FFMPEG_RESOURCE_CLAMP,
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_txt),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(tmp_final),
                ],
                timeout=60.0,
            )
        else:
            shutil.copy2(muxed_body, tmp_final)
        os.replace(tmp_final, final_out)
    finally:
        tmp_final.unlink(missing_ok=True)
        raw_video_mp4.unlink(missing_ok=True)
        muxed_body.unlink(missing_ok=True)

    out_info = probe_media_info(final_out)
    out_lufs_stats = measure_loudness_lufs(final_out)
    final_lufs = (
        round(float(out_lufs_stats["input_i"]), 2) if out_lufs_stats is not None else lufs_val
    )

    extra_warnings = [i.message for i in preflight.issues if i.level == "warn"]
    cover_9x16_path: Path | None = None
    youtube_3x2_path: Path | None = None
    publish_txt_path: Path | None = None
    publish_kit_path: Path | None = None

    # 6. Xuất Thumbnail Pro (9:16 + 3:2) & Publish Kit (trước khi auto_cleanup xóa source.mp4)
    if not is_preview and generate_packaging:
        _check_cancel()
        _notify(88.0, "Packaging", "Đang tạo Thumbnail Pro (9:16 + 3:2) & Publish Kit...")
        try:
            thumb_out = generate_viralls_thumbnails(
                project,
                src_path,
                renders_dir,
                plan=plan,
                build_dir=build_dir,
                brand_dir=bdir,
            )
            cover_9x16_path = thumb_out.get("cover_9x16")
            youtube_3x2_path = thumb_out.get("youtube_3x2")
        except Exception as exc:
            logger.warning("Sinh Thumbnail Pro Viralls lỗi (bỏ qua không chặn xuất): %s", exc)
            extra_warnings.append(f"Không sinh được ảnh bìa tự động: {exc}")

        try:
            kit_out = generate_viralls_publish_kit(project, renders_dir, use_llm=True)
            publish_txt_path = kit_out.get("publish_txt")
            publish_kit_path = kit_out.get("publish_kit_json")
        except Exception as exc:
            logger.warning("Sinh Publish Kit Viralls lỗi (bỏ qua không chặn xuất): %s", exc)
            extra_warnings.append(f"Không sinh được Publish Kit tự động: {exc}")

    # 7. Auto-cleanup source.mp4 khi xuất bản đẹp thành công
    _check_cancel()
    _notify(96.0, "Cleanup", "Đang dọn video nguồn tạm...")
    source_cleaned = False
    if (
        not is_preview
        and project.source.auto_cleanup_source
        and not keep_source
        and final_out.is_file()
        and final_out.stat().st_size > 1024
        and src_path.is_file()
        and src_path.resolve() == (build_dir / "source.mp4").resolve()
    ):
        src_path.unlink(missing_ok=True)
        source_cleaned = not src_path.exists()

    if (pdir / "project.json").is_file() and pdir.parent.name == "viralls":
        save_viralls_project(pdir.parent.parent, project)

    _notify(100.0, "Hoàn tất", "Hoàn tất xuất video Viralls")
    wiki_broll_count = sum(
        1
        for b in plan.beats
        if b.visual_source == "wikimedia_photo"
        and b.broll_image_path
        and Path(b.broll_image_path).is_file()
    )
    return VirallsRenderResult(
        mode=mode,
        output_path=final_out,
        master_audio_path=master_wav,
        storyboard_path=preflight.storyboard_path,
        width=out_info.width or out_w,
        height=out_info.height or out_h,
        fps=fps,
        duration_sec=out_info.duration_s or body_dur,
        alignment_source=align_src,
        whisper_fallback_reason=align_reason,
        integrated_lufs=final_lufs,
        source_cleaned=source_cleaned,
        used_fallback_tts=used_fallback_tts,
        preflight=preflight,
        cover_9x16_path=cover_9x16_path,
        youtube_3x2_path=youtube_3x2_path,
        publish_txt_path=publish_txt_path,
        publish_kit_path=publish_kit_path,
        selected_bgm_files=list(audio_audit.get("bgm") or []),
        selected_sfx_files=list(audio_audit.get("sfx") or []),
        overlays_used=overlays_used,
        wikimedia_broll_beats=wiki_broll_count,
        wikimedia_credits=[wc.model_dump(mode="json") for wc in (project.wikimedia_credits or ())],
        wiki_motions_used=wiki_motions_used,
        warnings=extra_warnings,
    )
