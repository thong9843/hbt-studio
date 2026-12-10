"""Audio-Video Time Lock: VieNeu-TTS per-beat & khóa nhịp [src_start, src_end] khớp giọng đọc."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import unicodedata
import wave
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, Field

from hbt.config import load_settings
from hbt.postv.voice import DEFAULT_NARRATOR, SynthItem, VieNeuProvider, VoiceProvider
from hbt.shared.audio_utils import write_fallback_speech_wav_atomic
from hbt.shared.ffmpeg_utils import (
    FFMPEG_RESOURCE_CLAMP,
    measure_audio_duration,
    run_ffmpeg_low_prio,
)
from hbt.stickv.audio import clean_tts_wav
from hbt.viralls.models import (
    BeatRole,
    EvidenceMode,
    ImpactFx,
    OrigAudioMode,
    SelectedSegment,
    ShotInfo,
    VirallsBeat,
    ViralSlotType,
    VisualSource,
)
from hbt.viralls.tts_pronunciation import normalize_viralls_tts_text

logger = logging.getLogger(__name__)

FREEZE_CALLOUT_DURATION_S = 0.70
BEAT_BREATH_PAD_S = 0.16
LAST_BEAT_TAIL_PAD_S = 0.42
MIN_BEAT_DURATION_S = 1.0
MIN_PAUSE_LISTEN_S = 0.80
MIN_MOTION_DURATION_S = 0.50
MAX_VISUAL_HOLD_S = 4.5
STANDARD_SPEED_MIN = 0.85
STANDARD_SPEED_MAX = 1.25
EXTENDED_SPEED_FLOOR = 0.65
SLOW_MO_TARGET_SPEED = 0.45
SLOW_MO_MAX_SPEED = 0.65


class ShotClip(BaseModel):
    """Một đoạn phát cụ thể bên trong đúng 1 shot sạch (không chồng shot bị cấm)."""

    shot_id: str = ""
    src_start: float = Field(ge=0.0)
    src_end: float = Field(ge=0.0)
    speed_factor: float = Field(default=1.0, gt=0.0)
    timeline_dur: float = Field(ge=0.0)


class BrollSegment(BaseModel):
    """Một lát cắt hình ảnh `<= 4.5s` bên trong 1 beat (Wikimedia hoặc clip nguồn)."""

    visual_source: VisualSource = "wikimedia_photo"
    image_path: str | None = None
    shot_clip: ShotClip | None = None
    timeline_dur: float = Field(ge=0.0)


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
    shot_ids: list[str] = Field(default_factory=list)
    shot_clips: list[ShotClip] = Field(default_factory=list)
    broll_segments: list[BrollSegment] = Field(default_factory=list)
    slot_type: ViralSlotType | None = None
    focus_shot_id: str | None = None
    focus_subject: str = ""
    visual_match: str = ""
    evidence_mode: EvidenceMode = "none"
    is_single_shot: bool = True
    visual_source: VisualSource = "source_video"
    broll_image_path: str | None = None
    broll_credit: str = ""
    broll_url: str = ""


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
        if beat.orig_audio_mode == "pause_listen" or beat.evidence_mode == "sfx_evidence":
            continue
        spoken = normalize_viralls_tts_text(beat.voice or "").strip()
        if not spoken:
            continue
        wav_path = target_dir / f"voice_{beat.id}.wav"
        hash_path = target_dir / f"voice_{beat.id}.sha256"
        sig = hashlib.sha256(
            f"{spoken}|{chosen_voice}|{voice_speed:.3f}|{int(tts_ok)}|v552pron".encode()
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


def _seg_idx_for_time(t: float, selected_segments: Sequence[SelectedSegment]) -> int:
    for i, seg in enumerate(selected_segments):
        if seg.local_start - 0.1 <= t <= seg.local_end + 0.1:
            return i
    return -1


def _cluster_of_shot(shot: ShotInfo) -> str:
    return (shot.visual_cluster_id or shot.shot_id).strip().upper()


def _plan_clean_shot_clips_for_beat(
    beat: VirallsBeat,
    *,
    motion_dur: float,
    target_dur_no_freeze: float,
    clean_shots: Sequence[ShotInfo],
    shot_map: dict[str, ShotInfo],
    banned_set: set[str],
    used_counts: dict[str, int],
    used_clusters: set[str],
    reserved_later_ids: set[str],
    selected_segments: Sequence[SelectedSegment],
    in_first_15s: bool = False,
    allow_multi_clip: bool = True,
) -> tuple[list[ShotClip], ImpactFx, float, float | None, str | None, str | None]:
    """Khớp 1 beat vào shot sạch độc nhất (0 lặp shot/cluster dHash) + Single-Shot Zoom Lock."""
    anchor_t = (float(beat.src_start) + float(beat.src_end)) / 2.0
    anchor_seg = _seg_idx_for_time(anchor_t, selected_segments)

    def _is_unused(s: ShotInfo, exclude_ids: set[str], exclude_clusters: set[str]) -> bool:
        sid = s.shot_id.upper()
        cid = _cluster_of_shot(s)
        return (
            sid not in exclude_ids
            and cid not in exclude_clusters
            and used_counts.get(sid, 0) == 0
            and cid not in used_clusters
        )

    def _pick_next(
        exclude_ids: set[str],
        exclude_clusters: set[str],
        after_t: float | None = None,
    ) -> ShotInfo | None:
        pool = [s for s in clean_shots if _is_unused(s, exclude_ids, exclude_clusters)]
        long_22 = [s for s in pool if (s.end - s.start) >= 2.2]
        if len(long_22) >= 2:
            pool = long_22
        elif in_first_15s:
            long_pool = [s for s in pool if (s.end - s.start) >= 1.8]
            if long_pool:
                pool = long_pool
        if not pool:
            return None
        local_pool = [s for s in pool if abs(s.mid - anchor_t) <= 32.0]
        tiers = (
            [s for s in local_pool if s.shot_id.upper() not in reserved_later_ids],
            local_pool,
            [s for s in pool if s.shot_id.upper() not in reserved_later_ids],
            pool,
        )
        cand_pool = next((t for t in tiers if t), None)
        if not cand_pool:
            return None

        def _key(s: ShotInfo) -> tuple[int, int, float]:
            same_seg = 0 if _seg_idx_for_time(s.mid, selected_segments) == anchor_seg else 1
            fwd = 0 if (after_t is None or s.start >= after_t - 0.05) else 1
            return (same_seg, fwd, abs(s.mid - anchor_t))

        return min(cand_pool, key=_key)

    seed_shots: list[ShotInfo] = []
    seen_local: set[str] = set()
    seen_local_clusters: set[str] = set()
    for raw_sid in beat.shot_ids or ():
        sid = str(raw_sid).strip().upper()
        if sid in shot_map and sid not in banned_set:
            sh = shot_map[sid]
            if _is_unused(sh, seen_local, seen_local_clusters):
                seed_shots.append(sh)
                seen_local.add(sid)
                seen_local_clusters.add(_cluster_of_shot(sh))

    if not seed_shots:
        # Tìm shot sạch chồng lấn khoảng gốc chưa bị dùng (cả shot lẫn visual cluster)
        ov_cands = [
            s
            for s in clean_shots
            if _is_unused(s, seen_local, seen_local_clusters)
            and s.end > beat.src_start + 0.05
            and s.start < beat.src_end - 0.05
        ]
        if ov_cands:
            unreserved_ov = [s for s in ov_cands if s.shot_id.upper() not in reserved_later_ids]
            pick_ov = unreserved_ov or ov_cands
            best = max(
                pick_ov,
                key=lambda s: min(beat.src_end, s.end) - max(beat.src_start, s.start),
            )
            seed_shots.append(best)
            seen_local.add(best.shot_id.upper())
            seen_local_clusters.add(_cluster_of_shot(best))
        else:
            picked = _pick_next(seen_local, seen_local_clusters)
            if picked is not None:
                seed_shots.append(picked)
                seen_local.add(picked.shot_id.upper())
                seen_local_clusters.add(_cluster_of_shot(picked))

    if not seed_shots:
        return ([], "none", 0.0, None, None, None)

    fx: ImpactFx = beat.impact_fx
    f_subj = (beat.focus_subject or "").strip()
    f_shot = (beat.focus_shot_id or "").strip().upper()
    callout = beat.callout_text
    freeze_dur = FREEZE_CALLOUT_DURATION_S if fx == "freeze_red_callout" else 0.0
    freeze_at = round(motion_dur * float(beat.impact_offset_ratio), 3) if freeze_dur > 0.0 else None

    eff_motion_dur = motion_dur
    single_shot_ok = False
    exceeds_hold_cap = target_dur_no_freeze > MAX_VISUAL_HOLD_S and allow_multi_clip
    if fx != "none" and len(seed_shots) == 1 and len(f_subj) >= 2 and not exceeds_hold_cap:
        s0 = seed_shots[0]
        sid0 = s0.shot_id.upper()
        if f_shot in ("", sid0) and sid0 not in banned_set:
            s0_span = max(0.05, s0.end - s0.start)
            if fx == "slow_mo_twist":
                single_shot_ok = s0_span >= (eff_motion_dur * SLOW_MO_TARGET_SPEED - 0.03)
            elif fx == "freeze_red_callout":
                # Cho phép giữ freeze tới 1.65s để cảnh bằng chứng ngắn >=2s vẫn trọn trong 1 shot
                needed_freeze = max(
                    FREEZE_CALLOUT_DURATION_S,
                    min(1.65, target_dur_no_freeze - s0_span / EXTENDED_SPEED_FLOOR),
                )
                cand_motion = max(MIN_MOTION_DURATION_S, target_dur_no_freeze - needed_freeze)
                if s0_span >= (cand_motion * EXTENDED_SPEED_FLOOR - 0.03):
                    freeze_dur = round(needed_freeze, 3)
                    eff_motion_dur = cand_motion
                    freeze_at = round(eff_motion_dur * float(beat.impact_offset_ratio), 3)
                    single_shot_ok = True
            else:
                single_shot_ok = s0_span >= (eff_motion_dur * EXTENDED_SPEED_FLOOR - 0.03)

    if single_shot_ok:
        s0 = seed_shots[0]
        s0_span = max(0.1, s0.end - s0.start)
        if fx == "slow_mo_twist":
            take = min(s0_span, max(0.25, eff_motion_dur * SLOW_MO_MAX_SPEED))
            spd = max(SLOW_MO_TARGET_SPEED, min(SLOW_MO_MAX_SPEED, take / eff_motion_dur))
        else:
            take = min(s0_span, max(eff_motion_dur * EXTENDED_SPEED_FLOOR, eff_motion_dur * 1.08))
            spd = max(EXTENDED_SPEED_FLOOR, min(STANDARD_SPEED_MAX, take / eff_motion_dur))
        used_counts[s0.shot_id.upper()] = used_counts.get(s0.shot_id.upper(), 0) + 1
        used_clusters.add(_cluster_of_shot(s0))
        clip = ShotClip(
            shot_id=s0.shot_id,
            src_start=round(s0.start, 3),
            src_end=round(min(s0.end, s0.start + take), 3),
            speed_factor=round(spd, 4),
            timeline_dur=round(eff_motion_dur, 3),
        )
        return ([clip], fx, freeze_dur, freeze_at, callout, s0.shot_id)

    # Không đủ điều kiện Single-Shot Zoom Lock -> ép impact_fx = "none" & ghép đủ shot sạch
    fx = "none"
    freeze_dur = 0.0
    freeze_at = None
    callout = None
    active_motion_dur = target_dur_no_freeze

    chosen = list(seed_shots)
    total_avail = sum(max(0.1, s.end - s.start) for s in chosen)
    while allow_multi_clip and (
        total_avail < active_motion_dur * 0.80
        or (active_motion_dur / max(1, len(chosen))) > MAX_VISUAL_HOLD_S
    ):
        nxt = _pick_next(seen_local, seen_local_clusters, after_t=chosen[-1].end)
        if nxt is None:
            break
        chosen.append(nxt)
        seen_local.add(nxt.shot_id.upper())
        seen_local_clusters.add(_cluster_of_shot(nxt))
        total_avail += max(0.1, nxt.end - nxt.start)

    chosen.sort(key=lambda s: s.start)

    spans = [max(0.1, s.end - s.start) for s in chosen]
    max_raw = active_motion_dur * STANDARD_SPEED_MAX
    if sum(spans) > max_raw:
        excess = sum(spans) - max_raw
        spans[-1] = max(min(0.45, spans[-1]), spans[-1] - excess)

    total_u = max(0.1, sum(spans))
    tl_durs: list[float] = []
    acc_tl = 0.0
    for i, u_span in enumerate(spans):
        if i == len(chosen) - 1:
            tl_d = round(max(0.1, active_motion_dur - acc_tl), 3)
        else:
            tl_d = round(max(0.15, active_motion_dur * (u_span / total_u)), 3)
            acc_tl += tl_d
        tl_durs.append(tl_d)

    # Khóa cứng không để bất kỳ sub-clip nào > 4.35s khi đã tách đa clip
    if len(tl_durs) >= 2 and active_motion_dur > MAX_VISUAL_HOLD_S:
        cap_sub = 4.35
        excess_tl = 0.0
        capped: list[float] = []
        for td in tl_durs:
            if td > cap_sub:
                excess_tl += td - cap_sub
                capped.append(cap_sub)
            else:
                capped.append(td)
        if excess_tl > 0.01:
            under_idxs = [j for j, td in enumerate(capped) if td < cap_sub - 0.15]
            if under_idxs:
                room = sum(cap_sub - capped[j] for j in under_idxs)
                for j in under_idxs:
                    add_t = excess_tl * ((cap_sub - capped[j]) / max(0.05, room))
                    capped[j] = round(min(cap_sub, capped[j] + add_t), 3)
            # Điều chỉnh phần tử cuối cho khớp tổng `active_motion_dur` nếu cần
            diff = round(active_motion_dur - sum(capped), 3)
            if abs(diff) > 1e-3:
                best_j = min(range(len(capped)), key=lambda j: capped[j])
                capped[best_j] = round(max(0.15, capped[best_j] + diff), 3)
        tl_durs = capped

    clips: list[ShotClip] = []
    for sh, u_span, tl_d in zip(chosen, spans, tl_durs, strict=True):
        used_counts[sh.shot_id.upper()] = used_counts.get(sh.shot_id.upper(), 0) + 1
        used_clusters.add(_cluster_of_shot(sh))
        c_spd = max(0.50, min(1.35, u_span / max(0.05, tl_d)))
        clips.append(
            ShotClip(
                shot_id=sh.shot_id,
                src_start=round(sh.start, 3),
                src_end=round(min(sh.end, sh.start + u_span), 3),
                speed_factor=round(c_spd, 4),
                timeline_dur=tl_d,
            )
        )
    return (clips, "none", 0.0, None, None, None)


def build_timelock_plan(
    beats: Sequence[VirallsBeat],
    source_duration_sec: float,
    voice_durations: dict[str, float],
    *,
    voice_wavs: dict[str, Path] | None = None,
    voice_speed: float = 1.08,
    voice_id: str = "adam_bua",
    used_fallback_tts: bool = False,
    shots: Sequence[ShotInfo] = (),
    banned_shot_ids: Sequence[str] = (),
    selected_segments: Sequence[SelectedSegment] = (),
) -> TimeLockPlan:
    """Tính lịch timeline liên tục từng beat và khóa tốc độ/biên cắt nguồn sạch."""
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

    raw_shot_map = {s.shot_id.upper(): s for s in shots}
    banned_set = {
        str(x).strip().upper()
        for x in banned_shot_ids
        if str(x).strip() and str(x).strip().upper() in raw_shot_map
    }
    # Cắt lùi biên 0.15s ở shot sạch kề shot bị cấm để tuyệt đối không lọt 1 khung chuyển cảnh
    trimmed_clean_shots: list[ShotInfo] = []
    for i, s in enumerate(shots):
        sid = s.shot_id.upper()
        if sid in banned_set:
            continue
        adj_prev = i > 0 and shots[i - 1].shot_id.upper() in banned_set
        adj_next = i + 1 < len(shots) and shots[i + 1].shot_id.upper() in banned_set
        st, en = s.start, s.end
        if en - st > 0.65:
            if adj_prev:
                st = round(min(en - 0.35, st + 0.15), 3)
            if adj_next and (en - st) > 0.50:
                en = round(max(st + 0.35, en - 0.15), 3)
        trimmed_clean_shots.append(
            s.model_copy(update={"start": st, "end": en, "mid": round((st + en) / 2.0, 3)})
        )

    smooth_trimmed = [s for s in trimmed_clean_shots if (s.end - s.start) >= 1.4]
    clean_shots = smooth_trimmed if len(smooth_trimmed) >= 3 else trimmed_clean_shots
    shot_map = {s.shot_id.upper(): s for s in trimmed_clean_shots}
    has_clean_shot_mode = len(shots) >= 2 and bool(clean_shots)
    used_counts: dict[str, int] = {}
    used_clusters: set[str] = set()

    for idx, beat in enumerate(beats):
        orig_s = max(0.0, min(float(beat.src_start), src_dur))
        orig_e = max(orig_s, min(float(beat.src_end), src_dur))
        b_shot_ids = list(beat.shot_ids or [])
        b_clips: list[ShotClip] = []
        b_fx = beat.impact_fx
        b_callout = beat.callout_text
        b_focus_shot = beat.focus_shot_id
        b_focus_subj = (beat.focus_subject or "").strip()
        b_orig_audio_mode: OrigAudioMode = beat.orig_audio_mode
        b_evidence_mode: EvidenceMode = beat.evidence_mode
        is_single = True
        b_visual_source: VisualSource = "source_video"
        b_broll_path: str | None = None
        b_broll_credit = ""
        b_broll_url = ""
        b_broll_segments: list[BrollSegment] = []
        if (
            beat.visual_source == "wikimedia_photo"
            and beat.broll_image_path
            and Path(beat.broll_image_path).is_file()
        ):
            b_visual_source = "wikimedia_photo"
            b_broll_path = str(beat.broll_image_path)
            b_broll_credit = beat.broll_credit
            b_broll_url = beat.broll_url

        if (
            b_orig_audio_mode == "pause_listen"
            or b_evidence_mode == "sfx_evidence"
            or not (beat.voice or "").strip()
        ):
            if (
                not (beat.voice or "").strip()
                and b_orig_audio_mode == "mute"
                and b_evidence_mode != "sfx_evidence"
            ):
                continue
            if has_clean_shot_mode:
                want_pause = b_orig_audio_mode == "pause_listen"
                has_audio_tags = any(s.audio_tag is not None for s in trimmed_clean_shots)
                unused_trimmed = [
                    s
                    for s in trimmed_clean_shots
                    if used_counts.get(s.shot_id.upper(), 0) == 0
                    and _cluster_of_shot(s) not in used_clusters
                ]
                ev_pool = (
                    [
                        s
                        for s in unused_trimmed
                        if (s.audio_tag == "clean_action" if has_audio_tags else True)
                    ]
                    if want_pause
                    else [
                        s
                        for s in clean_shots
                        if used_counts.get(s.shot_id.upper(), 0) == 0
                        and _cluster_of_shot(s) not in used_clusters
                    ]
                )
                req = next(
                    (s for sid in b_shot_ids for s in ev_pool if s.shot_id.upper() == sid.upper()),
                    None,
                )
                if req is None and ev_pool:
                    action_pool = [s for s in ev_pool if s.audio_tag == "clean_action"]
                    pick_pool = action_pool if action_pool else ev_pool
                    req = min(
                        pick_pool,
                        key=lambda s: abs(s.mid - (orig_s + orig_e) / 2.0),
                    )
                if req is None:
                    # Tất cả shot là host_speech hoặc hết clean_action -> khóa pause_listen
                    if want_pause:
                        b_orig_audio_mode = "mute"
                        if beat.beat_role == "evidence" or b_evidence_mode == "source_audio":
                            b_evidence_mode = "sfx_evidence"
                    if (
                        not (beat.voice or "").strip()
                        and b_orig_audio_mode == "mute"
                        and b_evidence_mode != "sfx_evidence"
                    ):
                        continue
                    unused_clean = [
                        s
                        for s in clean_shots
                        if used_counts.get(s.shot_id.upper(), 0) == 0
                        and _cluster_of_shot(s) not in used_clusters
                    ]
                    if not unused_clean:
                        continue
                    req = min(
                        unused_clean,
                        key=lambda s: abs(s.mid - (orig_s + orig_e) / 2.0),
                    )
                used_counts[req.shot_id.upper()] = used_counts.get(req.shot_id.upper(), 0) + 1
                used_clusters.add(_cluster_of_shot(req))
                eff_s, eff_e = round(req.start, 3), round(req.end, 3)
                b_shot_ids = [req.shot_id]
                raw_span = max(0.05, eff_e - eff_s)
                if b_evidence_mode == "sfx_evidence":
                    target_dur = round(max(1.4, min(2.0, raw_span)), 3)
                elif b_orig_audio_mode == "pause_listen" and (
                    b_evidence_mode == "source_audio" or beat.beat_role == "evidence"
                ):
                    target_dur = round(max(1.2, min(3.2, raw_span)), 3)
                    if raw_span > target_dur:
                        eff_e = round(eff_s + target_dur, 3)
                else:
                    target_dur = round(max(MIN_PAUSE_LISTEN_S, raw_span), 3)
                speed = round(max(0.5, min(1.35, (eff_e - eff_s) / target_dur)), 4)
                b_clips = [
                    ShotClip(
                        shot_id=req.shot_id,
                        src_start=eff_s,
                        src_end=eff_e,
                        speed_factor=speed,
                        timeline_dur=target_dur,
                    )
                ]
                b_fx = "none"
                b_callout = None
                b_focus_shot = None
            else:
                if b_evidence_mode == "sfx_evidence":
                    target_dur = round(max(1.4, min(2.0, orig_e - orig_s)), 3)
                    eff_s, eff_e, speed = round(orig_s, 3), round(orig_e, 3), 1.0
                else:
                    target_dur = round(max(MIN_PAUSE_LISTEN_S, orig_e - orig_s), 3)
                    eff_s, eff_e, speed = round(orig_s, 3), round(orig_e, 3), 1.0
            freeze_dur = 0.0
            freeze_at: float | None = None
            v_dur = 0.0
            v_wav = None
        else:
            v_dur = max(0.0, float(voice_durations.get(beat.id, 0.0)))
            pad = LAST_BEAT_TAIL_PAD_S if idx == last_voiced_idx else BEAT_BREATH_PAD_S
            base_target_dur = round(max(MIN_BEAT_DURATION_S, v_dur + pad), 3)
            if beat.impact_fx == "freeze_red_callout":
                freeze_dur = FREEZE_CALLOUT_DURATION_S
                motion_dur = max(MIN_MOTION_DURATION_S, base_target_dur - freeze_dur)
                target_dur = round(motion_dur + freeze_dur, 3)
                freeze_at = round(motion_dur * float(beat.impact_offset_ratio), 3)
            else:
                freeze_dur = 0.0
                motion_dur = base_target_dur
                target_dur = base_target_dur
                freeze_at = None

            def _build_wikimedia_split_segments(
                total_d: float,
                *,
                primary_path: str | None = b_broll_path,
                secondary_path: str | None = beat.broll_secondary_image_path,
                shot_ids_ref: list[str] = b_shot_ids,
            ) -> list[BrollSegment]:
                if not primary_path or total_d <= MAX_VISUAL_HOLD_S:
                    return []
                n_parts = max(2, math.ceil(total_d / 4.2))
                base_sub = round(total_d / n_parts, 3)
                sub_durs = [base_sub] * (n_parts - 1)
                sub_durs.append(round(max(0.4, total_d - sum(sub_durs)), 3))
                segs: list[BrollSegment] = [
                    BrollSegment(
                        visual_source="wikimedia_photo",
                        image_path=primary_path,
                        timeline_dur=sub_durs[0],
                    )
                ]
                has_sec = bool(
                    secondary_path
                    and Path(secondary_path).is_file()
                    and str(secondary_path) != str(primary_path)
                )
                for p_i in range(1, n_parts):
                    sd = sub_durs[p_i]
                    if p_i == 1 and has_sec:
                        segs.append(
                            BrollSegment(
                                visual_source="wikimedia_photo",
                                image_path=str(secondary_path),
                                timeline_dur=sd,
                            )
                        )
                        continue
                    extra_sh = next(
                        (
                            s
                            for s in trimmed_clean_shots
                            if used_counts.get(s.shot_id.upper(), 0) == 0
                            and _cluster_of_shot(s) not in used_clusters
                            and (s.end - s.start) >= 0.7
                        ),
                        None,
                    )
                    if extra_sh is not None:
                        used_counts[extra_sh.shot_id.upper()] = 1
                        used_clusters.add(_cluster_of_shot(extra_sh))
                        c_end = min(extra_sh.end, extra_sh.start + sd * STANDARD_SPEED_MAX)
                        take_s = max(0.2, c_end - extra_sh.start)
                        spd_s = round(max(0.50, min(1.35, take_s / max(0.1, sd))), 4)
                        clip_s = ShotClip(
                            shot_id=extra_sh.shot_id,
                            src_start=round(extra_sh.start, 3),
                            src_end=round(c_end, 3),
                            speed_factor=spd_s,
                            timeline_dur=sd,
                        )
                        shot_ids_ref.append(extra_sh.shot_id)
                        segs.append(
                            BrollSegment(
                                visual_source="source_video",
                                shot_clip=clip_s,
                                timeline_dur=sd,
                            )
                        )
                    else:
                        alt_img = (
                            str(secondary_path)
                            if (has_sec and segs[-1].image_path == primary_path)
                            else primary_path
                        )
                        segs.append(
                            BrollSegment(
                                visual_source="wikimedia_photo",
                                image_path=alt_img,
                                timeline_dur=sd,
                            )
                        )
                return segs

            if b_visual_source == "wikimedia_photo":
                b_shot_ids = []
                b_clips = []
                b_focus_shot = None
                if b_fx == "freeze_red_callout":
                    b_fx = "slow_push_in"
                    b_callout = None
                freeze_dur = 0.0
                freeze_at = None
                target_dur = base_target_dur
                eff_s, eff_e, speed = round(orig_s, 3), round(orig_e, 3), 1.0
                is_single = True
                b_broll_segments = _build_wikimedia_split_segments(target_dur)
                if b_broll_segments:
                    is_single = False
            elif has_clean_shot_mode:
                reserved_later = {
                    str(sid).strip().upper()
                    for b_later in beats[idx + 1 :]
                    for sid in (b_later.shot_ids or ())
                    if str(sid).strip() and b_later.visual_source != "wikimedia_photo"
                }
                remaining_unused_clusters = len(
                    {
                        _cluster_of_shot(s)
                        for s in clean_shots
                        if used_counts.get(s.shot_id.upper(), 0) == 0
                        and _cluster_of_shot(s) not in used_clusters
                    }
                )
                remaining_beats_after = sum(
                    1
                    for b_later in beats[idx + 1 :]
                    if not (
                        b_later.visual_source == "wikimedia_photo"
                        and b_later.broll_image_path
                        and Path(b_later.broll_image_path).is_file()
                    )
                )
                (
                    b_clips,
                    b_fx,
                    freeze_dur,
                    freeze_at,
                    b_callout,
                    b_focus_shot,
                ) = _plan_clean_shot_clips_for_beat(
                    beat,
                    motion_dur=motion_dur,
                    target_dur_no_freeze=base_target_dur,
                    clean_shots=clean_shots,
                    shot_map=shot_map,
                    banned_set=banned_set,
                    used_counts=used_counts,
                    used_clusters=used_clusters,
                    reserved_later_ids=reserved_later,
                    selected_segments=selected_segments,
                    in_first_15s=(cursor < 15.0),
                    allow_multi_clip=(
                        remaining_unused_clusters > remaining_beats_after + 1
                        or (
                            base_target_dur > MAX_VISUAL_HOLD_S
                            and remaining_unused_clusters >= remaining_beats_after + 1
                        )
                    ),
                )
                if not b_clips:
                    # Thử nốt các shot sạch < 1.4s còn chưa dùng trước khi rơi về Wikimedia
                    (
                        b_clips,
                        b_fx,
                        freeze_dur,
                        freeze_at,
                        b_callout,
                        b_focus_shot,
                    ) = _plan_clean_shot_clips_for_beat(
                        beat,
                        motion_dur=motion_dur,
                        target_dur_no_freeze=base_target_dur,
                        clean_shots=trimmed_clean_shots,
                        shot_map=shot_map,
                        banned_set=banned_set,
                        used_counts=used_counts,
                        used_clusters=used_clusters,
                        reserved_later_ids=reserved_later,
                        selected_segments=selected_segments,
                        in_first_15s=False,
                        allow_multi_clip=(base_target_dur > MAX_VISUAL_HOLD_S),
                    )
                if b_clips:
                    b_shot_ids = [c.shot_id for c in b_clips]
                    eff_s = b_clips[0].src_start
                    eff_e = b_clips[-1].src_end if len(b_clips) == 1 else b_clips[0].src_end
                    speed = b_clips[0].speed_factor
                    is_single = len(b_clips) == 1
                    target_dur = round(sum(c.timeline_dur for c in b_clips) + freeze_dur, 3)
                    # Nếu vẫn giữ 1 shot > 4.5s -> tách 2 lát <= 4.2s (Wikimedia hoặc shot sạch)
                    if len(b_clips) == 1 and (
                        b_clips[0].timeline_dur > MAX_VISUAL_HOLD_S
                        or target_dur > MAX_VISUAL_HOLD_S
                    ):
                        raw_c = b_clips[0]
                        d_first = round(min(4.1, target_dur * 0.52), 3)
                        d_second = round(max(0.4, target_dur - d_first), 3)
                        src_take = min(
                            max(0.2, raw_c.src_end - raw_c.src_start),
                            d_first * STANDARD_SPEED_MAX,
                        )
                        spd_first = round(max(0.50, min(1.35, src_take / max(0.1, d_first))), 4)
                        clip_first = ShotClip(
                            shot_id=raw_c.shot_id,
                            src_start=raw_c.src_start,
                            src_end=round(raw_c.src_start + src_take, 3),
                            speed_factor=spd_first,
                            timeline_dur=d_first,
                        )
                        has_wiki_fb = bool(
                            beat.broll_image_path and Path(beat.broll_image_path).is_file()
                        )
                        if has_wiki_fb:
                            b_clips = [clip_first]
                            b_fx = "none"
                            freeze_dur = 0.0
                            freeze_at = None
                            b_callout = None
                            b_focus_shot = None
                            is_single = False
                            b_broll_segments = [
                                BrollSegment(
                                    visual_source="source_video",
                                    shot_clip=clip_first,
                                    timeline_dur=d_first,
                                ),
                                BrollSegment(
                                    visual_source="wikimedia_photo",
                                    image_path=str(beat.broll_image_path),
                                    timeline_dur=d_second,
                                ),
                            ]
                            b_broll_credit = beat.broll_credit
                            b_broll_url = beat.broll_url
                        else:
                            avail_extra = [
                                s
                                for s in trimmed_clean_shots
                                if used_counts.get(s.shot_id.upper(), 0) == 0
                                and _cluster_of_shot(s) not in used_clusters
                                and (s.end - s.start) >= 0.45
                            ]
                            extra_sh = next(
                                (s for s in avail_extra if s.shot_id.upper() not in reserved_later),
                                avail_extra[0] if avail_extra else None,
                            )
                            if extra_sh is not None:
                                used_counts[extra_sh.shot_id.upper()] = 1
                                used_clusters.add(_cluster_of_shot(extra_sh))
                                ex_span = max(0.2, extra_sh.end - extra_sh.start)
                                ex_take = min(ex_span, d_second * STANDARD_SPEED_MAX)
                                ex_spd = round(
                                    max(0.50, min(1.35, ex_take / max(0.1, d_second))), 4
                                )
                                clip_second = ShotClip(
                                    shot_id=extra_sh.shot_id,
                                    src_start=round(extra_sh.start, 3),
                                    src_end=round(extra_sh.start + ex_take, 3),
                                    speed_factor=ex_spd,
                                    timeline_dur=d_second,
                                )
                                b_clips = [clip_first, clip_second]
                                b_shot_ids = [clip_first.shot_id, clip_second.shot_id]
                                eff_s = clip_first.src_start
                                eff_e = clip_first.src_end
                                speed = clip_first.speed_factor
                                b_fx = "none"
                                freeze_dur = 0.0
                                freeze_at = None
                                b_callout = None
                                b_focus_shot = None
                                is_single = False
                elif beat.broll_image_path and Path(beat.broll_image_path).is_file():
                    b_visual_source = "wikimedia_photo"
                    b_broll_path = str(beat.broll_image_path)
                    b_broll_credit = beat.broll_credit
                    b_broll_url = beat.broll_url
                    b_shot_ids = []
                    b_clips = []
                    b_focus_shot = None
                    freeze_dur = 0.0
                    freeze_at = None
                    target_dur = base_target_dur
                    b_broll_segments = _build_wikimedia_split_segments(target_dur)
                    is_single = not bool(b_broll_segments)
                else:
                    # Hết sạch mọi cụm cảnh độc nhất -> không lặp lại shot cũ!
                    continue
            else:
                eff_s, eff_e, speed = _fit_motion_window(beat, motion_dur, src_dur)
                if beat.impact_fx != "none" and not b_focus_subj:
                    is_single = True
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
                voice=(
                    beat.voice
                    if (b_orig_audio_mode != "pause_listen" and b_evidence_mode != "sfx_evidence")
                    else ""
                ),
                voice_dur_sec=round(v_dur, 3),
                voice_wav_path=v_wav,
                orig_audio_mode=b_orig_audio_mode,
                impact_fx=b_fx,
                impact_offset_ratio=beat.impact_offset_ratio,
                focus_xy=beat.focus_xy,
                callout_text=b_callout,
                sfx_query=beat.sfx_query,
                shot_ids=b_shot_ids,
                shot_clips=b_clips,
                broll_segments=b_broll_segments,
                slot_type=beat.slot_type,
                focus_shot_id=b_focus_shot,
                focus_subject=b_focus_subj,
                visual_match=beat.visual_match,
                evidence_mode=b_evidence_mode,
                is_single_shot=is_single,
                visual_source=b_visual_source,
                broll_image_path=b_broll_path,
                broll_credit=b_broll_credit,
                broll_url=b_broll_url,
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


def compute_max_visual_cluster_hold_s(
    plan: TimeLockPlan,
    shots: Sequence[ShotInfo] = (),
) -> float:
    """Đo thời gian đứng lì liên tiếp lâu nhất của 1 `visual_cluster_id` / ảnh tĩnh."""
    shot_map = {s.shot_id.upper(): s for s in shots}
    prev_key: str | None = None
    run_dur = 0.0
    max_hold = 0.0

    for beat in plan.beats:
        if beat.broll_segments:
            units = []
            for seg in beat.broll_segments:
                if seg.visual_source == "wikimedia_photo" and seg.image_path:
                    units.append((f"wiki:{seg.image_path}", float(seg.timeline_dur)))
                elif seg.shot_clip is not None:
                    sid = (seg.shot_clip.shot_id or "").upper()
                    sh = shot_map.get(sid)
                    cid = (sh.visual_cluster_id or sid) if sh is not None else (sid or beat.beat_id)
                    units.append((f"cluster:{cid}", float(seg.timeline_dur)))
        elif beat.visual_source == "wikimedia_photo" and beat.broll_image_path:
            units = [(f"wiki:{beat.broll_image_path}", float(beat.duration_sec))]
        elif beat.shot_clips:
            units = []
            for clip in beat.shot_clips:
                sid = (clip.shot_id or "").upper()
                sh = shot_map.get(sid)
                cid = (sh.visual_cluster_id or sid) if sh is not None else (sid or beat.beat_id)
                units.append((f"cluster:{cid}", float(clip.timeline_dur)))
        else:
            sid = (beat.shot_ids[0] if beat.shot_ids else beat.beat_id).upper()
            sh = shot_map.get(sid)
            cid = (sh.visual_cluster_id or sid) if sh is not None else sid
            units = [(f"cluster:{cid}", float(beat.duration_sec))]

        for key, dur in units:
            if key == prev_key:
                run_dur += dur
            else:
                prev_key = key
                run_dur = dur
            if run_dur > max_hold:
                max_hold = run_dur

    return round(max_hold, 3)
