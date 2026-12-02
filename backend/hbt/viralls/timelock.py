"""Audio-Video Time Lock: VieNeu-TTS per-beat & khóa nhịp [src_start, src_end] khớp giọng đọc."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import unicodedata
import wave
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from hbt.config import load_settings
from hbt.postv.voice import DEFAULT_NARRATOR, SynthItem, VieNeuProvider, VoiceProvider
from hbt.postv.voice_normalize import normalize_postv_voice, strip_voice_noise
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    measure_audio_duration,
    run_ffmpeg_low_prio,
)
from hbt.stickv.audio import clean_tts_wav
from hbt.viralls.models import BeatRole, ImpactFx, OrigAudioMode, VirallsBeat

logger = logging.getLogger(__name__)

FREEZE_CALLOUT_DURATION_S = 0.70
BEAT_BREATH_PAD_S = 0.16
LAST_BEAT_TAIL_PAD_S = 0.42
MIN_BEAT_DURATION_S = 1.0
MIN_PAUSE_LISTEN_S = 0.80
MIN_MOTION_DURATION_S = 0.50
STANDARD_SPEED_MIN = 0.85
STANDARD_SPEED_MAX = 1.25
EXTENDED_SPEED_FLOOR = 0.65
SLOW_MO_TARGET_SPEED = 0.45
SLOW_MO_MAX_SPEED = 0.65


class LockedBeat(BaseModel):
    """Một beat đã được khóa nhịp đồng bộ tuyệt đối giữa giọng đọc và hình ảnh nguồn."""

    beat_id: str
    beat_index: int
    beat_role: BeatRole = "build"
    intensity: int = Field(default=2, ge=1, le=5)
    timeline_start: float = Field(ge=0.0)
    timeline_end: float = Field(ge=0.0)
    duration_sec: float = Field(ge=0.0)
    orig_src_start: float = Field(ge=0.0)
    orig_src_end: float = Field(ge=0.0)
    eff_src_start: float = Field(ge=0.0)
    eff_src_end: float = Field(ge=0.0)
    speed_factor: float = Field(default=1.0, gt=0.0)
    freeze_at_local_s: float | None = None
    freeze_dur_s: float = Field(default=0.0, ge=0.0)
    voice: str = ""
    voice_dur_sec: float = Field(default=0.0, ge=0.0)
    voice_wav_path: Path | None = None
    orig_audio_mode: OrigAudioMode = "mute"
    impact_fx: ImpactFx = "none"
    impact_offset_ratio: float = Field(default=0.65, ge=0.0, le=1.0)
    focus_xy: tuple[float, float] = (0.5, 0.5)
    callout_text: str | None = None
    sfx_query: str | None = None


class TimeLockPlan(BaseModel):
    """Kế hoạch timeline tổng sau khi khóa nhịp toàn bộ beat của dự án Viralls."""

    beats: list[LockedBeat]
    source_duration_sec: float = Field(ge=0.0)
    total_duration_sec: float = Field(ge=0.0)
    voice_speed: float = Field(default=1.08, ge=0.7, le=1.5)
    voice_id: str = "adam_bua"
    used_fallback_tts: bool = False


def _fold_slug(value: str) -> str:
    s = (value or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def _wave_duration_us(wav_path: Path) -> int:
    with wave.open(str(wav_path), "rb") as wf:
        sr = max(1, wf.getframerate())
        frames = wf.getnframes()
        return int(round(frames * 1_000_000.0 / sr))


def _measure_wav_seconds(wav_path: Path) -> float:
    return measure_audio_duration(wav_path, fallback_us_fn=_wave_duration_us)


def _resolve_vieneu_voice_id(provider: VoiceProvider, requested: str) -> str:
    req = (requested or "").strip() or DEFAULT_NARRATOR
    req_fold = _fold_slug(req)
    try:
        voices = provider.list_voices()
    except Exception:
        return DEFAULT_NARRATOR if req_fold == "adam_bua" else req

    if not voices:
        return req
    for v in voices:
        if v.id == req or v.label == req:
            return v.id
    for v in voices:
        if _fold_slug(v.id) == req_fold or _fold_slug(v.label) == req_fold:
            return v.id
    for v in voices:
        if req_fold and (req_fold in _fold_slug(v.label) or req_fold in _fold_slug(v.id)):
            return v.id
    for v in voices:
        if _fold_slug(v.id) == _fold_slug(DEFAULT_NARRATOR) or "adam" in _fold_slug(v.label):
            return v.id
    return voices[0].id


def _apply_voice_tempo(wav_path: Path, speed: float) -> None:
    if abs(speed - 1.0) <= 0.01 or not wav_path.is_file():
        return
    clamped = max(0.7, min(1.5, float(speed)))
    tmp = wav_path.with_name(f"{wav_path.stem}.tempo.wav")
    try:
        run_ffmpeg_low_prio(
            [
                *FFMPEG_RESOURCE_CLAMP,
                "-i",
                wav_path,
                "-af",
                f"atempo={clamped:.4f}",
                "-ar",
                "24000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                tmp,
            ],
            timeout=30.0,
        )
        if tmp.is_file() and tmp.stat().st_size > 44:
            os.replace(tmp, wav_path)
    finally:
        tmp.unlink(missing_ok=True)


def synthesize_viralls_beats(
    beats: Sequence[VirallsBeat],
    out_dir: Path,
    *,
    voice_id: str = "adam_bua",
    voice_speed: float = 1.08,
    voice_provider: VoiceProvider | None = None,
    models_dir: Path | None = None,
    allow_fallback: bool = True,
    strict_tts: bool = False,
) -> tuple[dict[str, tuple[Path, float]], bool]:
    """Sinh WAV từng beat qua VieNeu-TTS (có cache SHA-256), chỉnh tempo & cắt lặng thừa."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    provider = voice_provider
    if provider is None:
        resolved_models = Path(models_dir) if models_dir is not None else load_settings().models_dir
        provider = VieNeuProvider(
            resolved_models,
            cache_file=resolved_models / "vieneu_voices_cache.json",
        )

    tts_ok = False
    try:
        tts_ok = bool(provider.status().ok)
    except Exception:
        tts_ok = False

    if not tts_ok and strict_tts:
        raise RuntimeError("VieNeu-TTS (.venv-tts) chưa sẵn sàng trên máy")

    chosen_voice = (
        _resolve_vieneu_voice_id(provider, voice_id) if tts_ok else (voice_id or DEFAULT_NARRATOR)
    )

    results: dict[str, tuple[Path, float]] = {}
    pending_items: list[tuple[VirallsBeat, str, Path, Path, str]] = []

    for beat in beats:
        if beat.orig_audio_mode == "pause_listen":
            continue
        spoken = normalize_postv_voice(strip_voice_noise(beat.voice or "")).strip()
        if not spoken:
            continue
        wav_path = target_dir / f"voice_{beat.id}.wav"
        hash_path = target_dir / f"voice_{beat.id}.sha256"
        sig = hashlib.sha256(
            f"{spoken}|{chosen_voice}|{voice_speed:.3f}|{int(tts_ok)}|v5pad190".encode()
        ).hexdigest()

        if (
            wav_path.is_file()
            and wav_path.stat().st_size > 44
            and hash_path.is_file()
            and hash_path.read_text(encoding="utf-8").strip() == sig
        ):
            results[beat.id] = (wav_path, _measure_wav_seconds(wav_path))
            continue

        pending_items.append((beat, spoken, wav_path, hash_path, sig))

    used_fallback = False
    if pending_items:
        if tts_ok:
            synth_batch = [
                SynthItem(text=spoken, voice_id=chosen_voice, out=wav_path)
                for _, spoken, wav_path, _, _ in pending_items
            ]
            try:
                provider.synthesize_many(synth_batch)
            except Exception as exc:
                if strict_tts or not allow_fallback:
                    raise
                logger.warning("VieNeu-TTS lỗi (%s), chuyển sang WAV dự phòng", exc)
                used_fallback = True
                for _, spoken, wav_path, _, _ in pending_items:
                    write_fallback_speech_wav_atomic(wav_path, spoken)
        else:
            if strict_tts or not allow_fallback:
                raise RuntimeError("VieNeu-TTS chưa khả dụng và không cho phép fallback")
            used_fallback = True
            for _, spoken, wav_path, _, _ in pending_items:
                write_fallback_speech_wav_atomic(wav_path, spoken)

        for beat, _, wav_path, hash_path, sig in pending_items:
            if not used_fallback:
                _apply_voice_tempo(wav_path, voice_speed)
            clean_tts_wav(wav_path, post_roll_ms=190, fade_out_ms=20, rms_thresh=0.010)
            dur = _measure_wav_seconds(wav_path)
            hash_path.write_text(sig, encoding="utf-8")
            results[beat.id] = (wav_path, dur)

    return results, used_fallback


def _expand_window_to_need(
    start: float,
    end: float,
    needed_src: float,
    source_duration: float,
) -> tuple[float, float]:
    """Nới `[start, end]` về cuối clip trước rồi mới lùi về 0.0 để đủ `needed_src`."""
    s = max(0.0, min(start, source_duration))
    e = max(s, min(end, source_duration))
    missing = needed_src - (e - s)
    if missing <= 1e-6:
        return s, e

    room_right = max(0.0, source_duration - e)
    take_right = min(missing, room_right)
    e += take_right
    missing -= take_right

    if missing > 1e-6 and s > 0.0:
        take_left = min(missing, s)
        s -= take_left
    return s, e


def _fit_motion_window(
    beat: VirallsBeat,
    motion_dur: float,
    source_duration: float,
) -> tuple[float, float, float]:
    """Khớp `[eff_start, eff_end]` & `speed_factor` với `motion_dur` trong `[0, source_dur]`."""
    dur_cap = max(0.2, float(source_duration))
    s = max(0.0, min(float(beat.src_start), dur_cap))
    e = max(s, min(float(beat.src_end), dur_cap))
    if e - s < 0.1:
        e = min(dur_cap, s + 0.5)
        if e - s < 0.1:
            s = max(0.0, dur_cap - 0.5)
            e = dur_cap

    if beat.impact_fx == "slow_mo_twist":
        desired_src = max(0.25, motion_dur * SLOW_MO_TARGET_SPEED)
        cur_span = e - s
        if cur_span < desired_src:
            s, e = _expand_window_to_need(s, e, desired_src, dur_cap)
        elif cur_span > motion_dur * SLOW_MO_MAX_SPEED:
            e = min(dur_cap, s + motion_dur * SLOW_MO_MAX_SPEED)
        actual_span = max(0.1, e - s)
        speed = max(SLOW_MO_TARGET_SPEED, min(SLOW_MO_MAX_SPEED, actual_span / motion_dur))
        return round(s, 3), round(e, 3), round(speed, 4)

    src_span = max(0.1, e - s)
    ratio = src_span / motion_dur
    if STANDARD_SPEED_MIN <= ratio <= STANDARD_SPEED_MAX:
        return round(s, 3), round(e, 3), round(ratio, 4)

    if ratio < STANDARD_SPEED_MIN:
        desired_src = motion_dur * 0.92
        s, e = _expand_window_to_need(s, e, desired_src, dur_cap)
        new_span = max(0.1, e - s)
        speed = max(EXTENDED_SPEED_FLOOR, min(1.0, new_span / motion_dur))
        return round(s, 3), round(e, 3), round(speed, 4)

    # Thừa hình (ratio > 1.25): cắt gọn đuôi để tốc độ <= 1.25x
    e = min(dur_cap, s + motion_dur * STANDARD_SPEED_MAX)
    new_span = max(0.1, e - s)
    speed = min(STANDARD_SPEED_MAX, new_span / motion_dur)
    return round(s, 3), round(e, 3), round(speed, 4)


def build_timelock_plan(
    beats: Sequence[VirallsBeat],
    source_duration_sec: float,
    voice_durations: dict[str, float],
    *,
    voice_wavs: dict[str, Path] | None = None,
    voice_speed: float = 1.08,
    voice_id: str = "adam_bua",
    used_fallback_tts: bool = False,
) -> TimeLockPlan:
    """Tính lịch timeline liên tục từng beat và khóa tốc độ/biên cắt nguồn."""
    src_dur = max(0.2, float(source_duration_sec))
    wav_map = voice_wavs or {}
    locked: list[LockedBeat] = []
    cursor = 0.0
    last_voiced_idx = max(
        (
            i
            for i, b in enumerate(beats)
            if b.orig_audio_mode != "pause_listen" and (b.voice or "").strip()
        ),
        default=-1,
    )

    for idx, beat in enumerate(beats):
        orig_s = max(0.0, min(float(beat.src_start), src_dur))
        orig_e = max(orig_s, min(float(beat.src_end), src_dur))

        if beat.orig_audio_mode == "pause_listen" or not (beat.voice or "").strip():
            target_dur = round(max(MIN_PAUSE_LISTEN_S, orig_e - orig_s), 3)
            eff_s, eff_e, speed = round(orig_s, 3), round(orig_e, 3), 1.0
            freeze_dur = 0.0
            freeze_at: float | None = None
            v_dur = 0.0
            v_wav = None
        else:
            v_dur = max(0.0, float(voice_durations.get(beat.id, 0.0)))
            pad = LAST_BEAT_TAIL_PAD_S if idx == last_voiced_idx else BEAT_BREATH_PAD_S
            target_dur = round(max(MIN_BEAT_DURATION_S, v_dur + pad), 3)
            if beat.impact_fx == "freeze_red_callout":
                freeze_dur = FREEZE_CALLOUT_DURATION_S
                motion_dur = max(MIN_MOTION_DURATION_S, target_dur - freeze_dur)
                target_dur = round(motion_dur + freeze_dur, 3)
                freeze_at = round(motion_dur * float(beat.impact_offset_ratio), 3)
            else:
                freeze_dur = 0.0
                motion_dur = target_dur
                freeze_at = None

            eff_s, eff_e, speed = _fit_motion_window(beat, motion_dur, src_dur)
            v_wav = wav_map.get(beat.id)

        t_start = round(cursor, 3)
        t_end = round(cursor + target_dur, 3)
        cursor = t_end

        locked.append(
            LockedBeat(
                beat_id=beat.id,
                beat_index=idx,
                beat_role=beat.beat_role,
                intensity=beat.intensity,
                timeline_start=t_start,
                timeline_end=t_end,
                duration_sec=round(t_end - t_start, 3),
                orig_src_start=round(orig_s, 3),
                orig_src_end=round(orig_e, 3),
                eff_src_start=eff_s,
                eff_src_end=eff_e,
                speed_factor=speed,
                freeze_at_local_s=freeze_at,
                freeze_dur_s=freeze_dur,
                voice=beat.voice if beat.orig_audio_mode != "pause_listen" else "",
                voice_dur_sec=round(v_dur, 3),
                voice_wav_path=v_wav,
                orig_audio_mode=beat.orig_audio_mode,
                impact_fx=beat.impact_fx,
                impact_offset_ratio=beat.impact_offset_ratio,
                focus_xy=beat.focus_xy,
                callout_text=beat.callout_text,
                sfx_query=beat.sfx_query,
            )
        )

    return TimeLockPlan(
        beats=locked,
        source_duration_sec=round(src_dur, 3),
        total_duration_sec=round(cursor, 3),
        voice_speed=voice_speed,
        voice_id=voice_id,
        used_fallback_tts=used_fallback_tts,
    )
