"""Tầng 3 — AudioBuilder: VieNeu-TTS, BGM skip intro, Delta dB [-16, -12] & -14 LUFS."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import wave
from pathlib import Path
from typing import Any

import numpy as np

from hbt.config import load_settings
from hbt.pipeline.ffutil import media_duration
from hbt.shared.asset_director.freshness import FreshnessMemory
from hbt.shared.audio_mix import (
    AUDIO_EXTS,
    MASTER_SR,
    clean_tts_wav,
    find_energetic_bgm_start,
    master_loudnorm_48k,
    mix_bgm_with_delta_db,
    prepare_sfx_clip,
    read_wav_stereo_float32,
    render_smart_bgm_wav,
    write_stereo_wav_atomic,
)
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import FFMPEG_RESOURCE_CLAMP, run_ffmpeg_low_prio
from hbt.shared.tts_client import create_vieneu_provider, resolve_voice_id
from hbt.viralls.contracts import AudioTrack, MediaPlan, StoryPlan

logger = logging.getLogger(__name__)

_BGM_BLOCK_KWS = (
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
    "cartoon",
    "ukulele",
    "lullaby",
    "playful",
    "hài hước",
    "vui nhộn",
)
_SFX_BLOCK_KWS = (
    "cartoon",
    "boing",
    "comedy",
    "funny",
    "laugh",
    "horn",
    "honk",
    "whistle",
    "clown",
    "bonk",
    "pop",
)
_SFX_CLEAN_KWS = (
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
)


def _measure_wav_sec(wav_path: Path) -> float:
    with wave.open(str(wav_path), "rb") as wf:
        return round(wf.getnframes() / float(max(1, wf.getframerate())), 4)


def _apply_tempo(wav_path: Path, speed: float) -> None:
    spd = max(0.7, min(1.5, float(speed)))
    if abs(spd - 1.0) <= 0.02:
        return
    tmp = wav_path.with_name(f"{wav_path.stem}.spd.wav")
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                str(wav_path),
                "-af",
                f"atempo={spd:.4f}",
                "-c:a",
                "pcm_s16le",
                str(tmp),
            ],
            timeout=30.0,
        )
        os.replace(tmp, wav_path)
    finally:
        tmp.unlink(missing_ok=True)


def synthesize_story_voices(
    story_plan: StoryPlan,
    out_dir: Path,
    *,
    voice_id: str = "adam_bua",
    voice_speed: float = 1.08,
    voice_provider: Any = None,
    models_dir: Path | None = None,
    allow_fallback: bool = True,
    strict_tts: bool = False,
) -> tuple[dict[str, tuple[Path, float]], bool]:
    """Sinh WAV VieNeu-TTS theo `StoryBeatSpec.spoken_text` (cache SHA-256 `v611pron`)."""
    tdir = Path(out_dir)
    tdir.mkdir(parents=True, exist_ok=True)
    provider = voice_provider or create_vieneu_provider(models_dir or load_settings().models_dir)
    tts_ok = False
    voices: list[str] = []
    try:
        st = provider.status()
        tts_ok = bool(st.ok)
        voices = [str(getattr(v, "id", v)) for v in provider.list_voices()] if tts_ok else []
    except Exception:
        tts_ok = False
    if not tts_ok and strict_tts:
        raise RuntimeError("VieNeu-TTS (.venv-tts) chưa sẵn sàng")
    chosen_voice = (
        resolve_voice_id(voice_id, "adam_bua", available_voices=voices)
        if tts_ok
        else (voice_id or "adam_bua")
    )

    results: dict[str, tuple[Path, float]] = {}
    pending: list[tuple[str, str, Path, Path, str]] = []
    for sb in story_plan.beats:
        if (
            sb.orig_audio_mode == "pause_listen"
            or sb.evidence_mode == "sfx_evidence"
            or not sb.spoken_text.strip()
        ):
            continue
        wav_p = tdir / f"voice_{sb.beat_id}.wav"
        h_p = tdir / f"voice_{sb.beat_id}.sha256"
        sig = hashlib.sha256(
            f"{sb.spoken_text}|{chosen_voice}|{voice_speed:.3f}|{int(tts_ok)}|v611pron".encode()
        ).hexdigest()
        if (
            wav_p.is_file()
            and wav_p.stat().st_size > 44
            and h_p.is_file()
            and h_p.read_text(encoding="utf-8").strip() == sig
        ):
            results[sb.beat_id] = (wav_p, _measure_wav_sec(wav_p))
            continue
        pending.append((sb.beat_id, sb.spoken_text, wav_p, h_p, sig))

    used_fb = False
    if pending:
        if tts_ok:
            try:
                from hbt.shared.tts_client import synthesize_vieneu_batch

                synthesize_vieneu_batch(
                    [(sp, chosen_voice, wp) for _, sp, wp, _, _ in pending],
                    models_dir=models_dir or load_settings().models_dir,
                    voice_provider=provider,
                )
            except Exception as exc:
                if strict_tts or not allow_fallback:
                    raise
                logger.warning("VieNeu-TTS lỗi (%s), dùng WAV dự phòng", exc)
                used_fb = True
                for _, sp, wp, _, _ in pending:
                    write_fallback_speech_wav_atomic(wp, sp)
        else:
            if strict_tts or not allow_fallback:
                raise RuntimeError("VieNeu-TTS chưa khả dụng")
            used_fb = True
            for _, sp, wp, _, _ in pending:
                write_fallback_speech_wav_atomic(wp, sp)

        for bid, _, wp, hp, sig in pending:
            if not used_fb:
                _apply_tempo(wp, voice_speed)
            clean_tts_wav(wp, post_roll_ms=190, fade_out_ms=20, rms_thresh=0.010)
            hp.write_text(sig, encoding="utf-8")
            results[bid] = (wp, _measure_wav_sec(wp))
    return results, used_fb


def select_viralls_bgm_profile(topic_text: str, music_mood: str, narrative_tone: str = "") -> str:
    hay = f"{topic_text} {music_mood} {narrative_tone}".lower()
    if (music_mood or "").strip().lower() in ("hai_huoc", "fun", "comedy", "upbeat", "vui_nhon"):
        return "playful_upbeat"
    if any(
        k in hay
        for k in (
            "siêu xe",
            "ferrari",
            "lamborghini",
            "bugatti",
            "koenigsegg",
            "mclaren",
            "porsche",
            "gt-r",
            "động cơ",
            "tốc độ",
            "racing",
            "supercar",
            "hypercar",
        )
    ):
        return "energetic_drive"
    if any(
        k in hay for k in ("cảm động", "nghị lực", "gia đình", "cuộc đời", "tâm sự", "emotional")
    ):
        return "cinematic_emotional"
    return "suspense_dark"


def _pick_bgm_playlist(
    library_dir: Path,
    total_dur: float,
    *,
    profile: str,
    preferred_track: str,
    mem: FreshnessMemory | None,
    record_usage: bool,
) -> list[Path]:
    if (preferred_track or "auto").strip().lower() == "none":
        return []
    mdir = (
        library_dir / "music"
        if (library_dir / "music").is_dir()
        else library_dir.parent / "assets" / "music"
    )
    if not mdir.is_dir():
        return []
    idx_meta: dict[str, str] = {}
    if (mdir / "index.json").is_file():
        try:
            for row in json.loads((mdir / "index.json").read_text(encoding="utf-8")):
                if isinstance(row, dict) and row.get("file"):
                    idx_meta[str(row["file"]).lower()] = " ".join(
                        [
                            str(row.get("title") or ""),
                            *(map(str, row.get("moods") or [])),
                            *(map(str, row.get("tags") or [])),
                        ]
                    ).lower()
        except Exception:
            pass
    files = sorted(f for f in mdir.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS)
    pref = (preferred_track or "auto").strip().lower()
    if pref != "auto":
        vetted = [
            f for f in files if f.name.lower() == Path(pref).name.lower() or f.stem.lower() == pref
        ]
    elif profile == "playful_upbeat":
        vetted = [
            f
            for f in files
            if any(
                k in f"{f.stem.lower()} {idx_meta.get(f.name.lower(), '')}"
                for k in ("upbeat", "happy", "fun", "quirky", "vlog")
            )
        ] or files
    else:
        want = (
            (
                "phonk",
                "drive",
                "energetic",
                "action",
                "sport",
                "synth",
                "rock",
                "epic",
                "drama",
                "tension",
            )
            if profile == "energetic_drive"
            else ("drama", "dark", "tension", "suspense", "cinematic", "mystery", "epic")
        )
        clean = [
            f
            for f in files
            if not any(
                b in f"{f.stem.lower()} {idx_meta.get(f.name.lower(), '')}" for b in _BGM_BLOCK_KWS
            )
        ]
        vetted = [
            f
            for f in clean
            if any(w in f"{f.stem.lower()} {idx_meta.get(f.name.lower(), '')}" for w in want)
        ] or clean
    if not vetted:
        return []
    if mem is not None and pref == "auto":
        seq = mem.current_video_seq()
        vetted = sorted(vetted, key=lambda f: mem.cooldown_penalty("bgm", f.name, video_seq=seq))
    playlist: list[Path] = []
    acc = 0.0
    i = 0
    while acc < max(total_dur + 4.0, 10.0) and i < 24:
        tr = vetted[i % len(vetted)]
        d = max(5.0, float(media_duration(tr) or 30.0))
        playlist.append(tr)
        acc += d if len(playlist) == 1 else max(1.0, d - 2.0)
        i += 1
    if mem is not None and record_usage and playlist:
        seq = mem.advance_video_seq()
        mem.record_usage(
            "bgm", playlist[0].name, source="local", source_id=playlist[0].stem, video_seq=seq
        )
    return playlist


def _pick_sfx(library_dir: Path, kind: str) -> Path | None:
    sdir = (
        library_dir / "sfx"
        if (library_dir / "sfx").is_dir()
        else library_dir.parent / "assets" / "sfx"
    )
    if not sdir.is_dir():
        return None
    files = [
        f
        for f in sorted(sdir.iterdir())
        if f.is_file()
        and f.suffix.lower() in AUDIO_EXTS
        and not any(b in f.stem.lower() for b in _SFX_BLOCK_KWS)
    ]
    clean = [f for f in files if any(k in f.stem.lower() for k in _SFX_CLEAN_KWS)] or files
    if not clean:
        return None
    prefs = (
        ("bass", "drop", "boom", "hit", "sting", "reveal")
        if kind == "twist"
        else ("whoosh", "swoosh", "riser")
    )
    matched = [f for f in clean if any(p in f.stem.lower() for p in prefs)]
    return (matched or clean)[0]


def _place_audio(
    dst: np.ndarray, src: np.ndarray, start_sample: int, *, max_samples: int | None = None
) -> None:
    if len(src) == 0 or start_sample >= len(dst):
        return
    s0 = max(0, start_sample)
    take = min(len(src), len(dst) - s0)
    if max_samples is not None:
        take = min(take, max(0, max_samples))
    if take > 0:
        dst[s0 : s0 + take] += src[:take]


def _extract_source_pause_audio(
    source_path: Path,
    src_start: float,
    src_end: float,
    out_wav: Path,
) -> np.ndarray | None:
    """Trích tiếng nhân vật gốc (`pause_listen`) tại `[src_start, src_end]` chuẩn 44.1kHz."""
    src = Path(source_path)
    if not src.is_file():
        return None
    span = max(0.3, float(src_end) - float(src_start))
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-ss",
                f"{max(0.0, float(src_start)):.3f}",
                "-t",
                f"{span:.3f}",
                "-i",
                str(src),
                "-vn",
                "-ac",
                "2",
                "-ar",
                str(MASTER_SR),
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ],
            timeout=20.0,
        )
        if not out_wav.is_file():
            return None
        arr = read_wav_stereo_float32(out_wav)
        if len(arr) == 0:
            return None
        rms = float(np.sqrt(np.mean(arr**2)))
        if rms > 1e-4:
            # Đưa âm lượng câu nói gốc tương đương giọng thuyết minh (~0.16 RMS, trần peak 0.85)
            gain = min(4.0, 0.16 / rms)
            arr = arr * np.float32(gain)
            peak = float(np.max(np.abs(arr)))
            if peak > 0.85:
                arr = arr * np.float32(0.85 / peak)
        fade_n = min(len(arr) // 6, int(0.025 * MASTER_SR))
        if fade_n > 2:
            ramp = np.linspace(0.0, 1.0, fade_n, dtype=np.float32)[:, None]
            arr[:fade_n] *= ramp
            arr[-fade_n:] *= ramp[::-1]
        return arr
    except Exception:
        return None


def build_audio_track(
    media_plan: MediaPlan,
    story_plan: StoryPlan,
    voice_wavs: dict[str, Path],
    source_path: Path,
    build_dir: Path,
    *,
    music_mood: str = "kich_tinh",
    bgm_track: str = "auto",
    narrative_tone: str = "",
    library_dir: Path | None = None,
    workspace_dir: Path | None = None,
    record_bgm_usage: bool = False,
    mute_source_on_vo: bool = True,
    used_fallback_tts: bool = False,
) -> AudioTrack:
    """Dựng `viralls_voice_full.wav` + BGM skip intro + SFX twist -> `viralls_master_audio.wav`."""
    _ = mute_source_on_vo
    bdir = Path(build_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    total_dur = max(0.5, float(media_plan.total_duration_sec))
    n_total = int(round(total_dur * MASTER_SR))

    voice_buf = np.zeros((n_total, 2), dtype=np.float32)
    voice_mask = np.zeros(n_total, dtype=bool)
    voice_regions: list[tuple[int, int]] = []
    pause_regions: list[tuple[int, int]] = []
    sfx_ev_regions: list[tuple[int, int]] = []
    drop_regions: list[tuple[int, int]] = []

    for mb in media_plan.beats:
        s0 = int(round(mb.timeline_start * MASTER_SR))
        e0 = int(round(mb.timeline_end * MASTER_SR))
        if mb.orig_audio_mode == "pause_listen":
            pause_regions.append((s0, e0))
            if mb.subclips:
                sc0 = mb.subclips[0]
                q_st, q_en = sc0.src_start, sc0.src_end
            else:
                q_st, q_en = 0.0, mb.duration_sec
            tmp_quote = bdir / f"pause_{mb.beat_id}.wav"
            try:
                q_arr = _extract_source_pause_audio(source_path, q_st, q_en, tmp_quote)
                if q_arr is not None and len(q_arr) > 0:
                    max_n = int(round(mb.duration_sec * MASTER_SR))
                    _place_audio(voice_buf, q_arr, s0, max_samples=max_n)
            finally:
                tmp_quote.unlink(missing_ok=True)
            continue
        if mb.evidence_mode == "sfx_evidence":
            sfx_ev_regions.append((s0, e0))
            continue
        wp = voice_wavs.get(mb.beat_id)
        if wp is not None and Path(wp).is_file():
            clip = read_wav_stereo_float32(Path(wp))
            max_n = int(round(mb.duration_sec * MASTER_SR))
            _place_audio(voice_buf, clip, s0, max_samples=max_n)
            v_len = min(len(clip), max_n, max(0, n_total - s0))
            if v_len > 0:
                voice_mask[max(0, s0) : max(0, s0) + v_len] = True
                voice_regions.append((max(0, s0), max(0, s0) + v_len))
        if mb.slot_type == "twist_reveal" and mb.timeline_start >= 0.3:
            drop_regions.append((int(round((mb.timeline_start - 0.25) * MASTER_SR)), s0))

    active_mask = voice_mask & (np.abs(voice_buf[:, 0]) > 0.008)
    voice_full_wav = bdir / "viralls_voice_full.wav"
    write_stereo_wav_atomic(voice_full_wav, voice_buf)

    lib = Path(library_dir) if library_dir is not None else Path("library")
    sfx_buf = np.zeros((n_total, 2), dtype=np.float32)
    sfx_files: list[str] = []
    for mb in media_plan.beats:
        if mb.slot_type == "twist_reveal" and story_plan.narrative_mode == "plot_twist_misdirect":
            sfx_src = _pick_sfx(lib, "twist")
            if sfx_src is not None:
                tmp_sfx = bdir / f"sfx_{mb.beat_id}.wav"
                try:
                    prepare_sfx_clip(sfx_src, tmp_sfx, max_dur_s=0.65)
                    arr = read_wav_stereo_float32(tmp_sfx) * np.float32(0.32)
                    _place_audio(sfx_buf, arr, int(round(mb.timeline_start * MASTER_SR)))
                    sfx_files.append(sfx_src.name)
                finally:
                    tmp_sfx.unlink(missing_ok=True)
                break

    topic = f"{story_plan.headline_text} " + " ".join(b.voice for b in story_plan.beats)
    bgm_profile = select_viralls_bgm_profile(topic, music_mood, narrative_tone)
    ws = Path(workspace_dir) if workspace_dir is not None else bdir.parent.parent
    mem = FreshnessMemory(ws / "asset_usage.json")
    playlist = _pick_bgm_playlist(
        lib,
        total_dur,
        profile=bgm_profile,
        preferred_track=bgm_track,
        mem=mem,
        record_usage=record_bgm_usage,
    )

    bgm_buf = np.zeros((n_total, 2), dtype=np.float32)
    bgm_start_sec = 0.0
    delta_db: float | None = None
    bgm_wav = bdir / "viralls_bgm.wav"
    if playlist:
        bgm_start_sec = find_energetic_bgm_start(playlist[0], total_dur)
        built_bgm = render_smart_bgm_wav(playlist, total_dur, bgm_wav, start_sec=bgm_start_sec)
        if built_bgm is not None and built_bgm.is_file():
            raw_bgm = read_wav_stereo_float32(built_bgm)
            bgm_buf, delta_db = mix_bgm_with_delta_db(
                voice_buf,
                raw_bgm,
                active_mask,
                target_delta_db=-14.0,
                voice_regions=voice_regions,
                pause_regions=pause_regions,
                sfx_evidence_regions=sfx_ev_regions,
                silence_drop_regions=drop_regions,
            )
            write_stereo_wav_atomic(bdir / "viralls_bgm_ducked.wav", bgm_buf)

    raw_mix = voice_buf + sfx_buf + bgm_buf
    peak = float(np.max(np.abs(raw_mix))) if len(raw_mix) else 0.0
    if peak > 0.96:
        raw_mix = raw_mix * np.float32(0.96 / peak)
    raw_mix_wav = bdir / "viralls_raw_mix.wav"
    write_stereo_wav_atomic(raw_mix_wav, raw_mix)

    master_wav = bdir / "viralls_master_audio.wav"
    lufs = master_loudnorm_48k(raw_mix_wav, master_wav, total_dur=total_dur, target_lufs=-14.0)

    return AudioTrack(
        voice_full_wav=voice_full_wav,
        master_wav=master_wav,
        total_duration_sec=total_dur,
        integrated_lufs=lufs,
        bgm_to_voice_delta_db=delta_db,
        bgm_files=tuple(dict.fromkeys(p.name for p in playlist)),
        sfx_files=tuple(sfx_files),
        bgm_profile=bgm_profile,
        bgm_start_sec=bgm_start_sec,
        used_fallback_tts=used_fallback_tts,
        voice_wavs=dict(voice_wavs),
    )
