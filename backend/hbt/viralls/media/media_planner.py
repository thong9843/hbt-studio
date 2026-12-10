"""Tầng 2 — MediaPlanner bất biến: 1 nơi duy nhất khóa `source_video`, chia <= 4.5s & chống lặp."""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path

import httpx

from hbt.shared.ffmpeg_utils import probe_media_info
from hbt.viralls.contracts import (
    MediaBeatSpec,
    MediaPlan,
    MediaSubClip,
    StoryPlan,
)
from hbt.viralls.director.blueprint import should_lock_source_video_only
from hbt.viralls.media.wikimedia_filter import resolve_wikimedia_for_beat
from hbt.viralls.models import ShotInfo, VirallsProject, WikimediaCredit

MAX_VISUAL_CLUSTER_HOLD_S = 4.5
MIN_SPEED = 0.75
MAX_SPEED = 1.35
MOTION_CYCLE: tuple[str, ...] = ("slow_push_in", "pan_right", "slow_pull_out", "pan_left")
_PRE_TWIST_SLOTS = frozenset({"hook_bait", "setup_misdirect", "tension_clue"})


def compute_max_visual_cluster_hold_s(plan: MediaPlan) -> float:
    """Đo thời lượng giữ tối đa trên 1 cụm cảnh liên tiếp trong `MediaPlan`."""
    max_hold = 0.0
    cur_key: str | None = None
    cur_dur = 0.0
    for beat in plan.beats:
        for sc in beat.subclips:
            key = sc.visual_cluster_id or (
                sc.image_path if sc.visual_source == "wikimedia_photo" else sc.shot_id
            )
            if key == cur_key:
                cur_dur += sc.timeline_dur
            else:
                max_hold = max(max_hold, cur_dur)
                cur_key = key
                cur_dur = sc.timeline_dur
    return round(max(max_hold, cur_dur), 3)


def _fit_shot_speed(shot_span: float, target_dur: float) -> tuple[float, float]:
    if target_dur <= 0.05:
        return min(shot_span, 0.5), 1.0
    raw_spd = shot_span / target_dur
    if raw_spd < MIN_SPEED:
        return shot_span, MIN_SPEED
    if raw_spd > MAX_SPEED:
        return min(shot_span, target_dur * MAX_SPEED), MAX_SPEED
    return shot_span, round(raw_spd, 4)


def _pick_unused_shot(
    shots: Sequence[ShotInfo],
    *,
    preferred_id: str | None,
    used_shot_ids: set[str],
    used_clusters: set[str],
    hard_banned: set[str],
    soft_banned: set[str],
    spoiler_banned: set[str],
) -> ShotInfo | None:
    if preferred_id:
        for sh in shots:
            su = sh.shot_id.upper()
            if (
                su == preferred_id.upper()
                and su not in used_shot_ids
                and su not in hard_banned
                and su not in spoiler_banned
                and su not in soft_banned
            ):
                if not sh.visual_cluster_id or sh.visual_cluster_id not in used_clusters:
                    return sh
    for tier_allow_soft, tier_allow_cluster in ((False, False), (True, False), (True, True)):
        for sh in shots:
            su = sh.shot_id.upper()
            if su in used_shot_ids or su in hard_banned or su in spoiler_banned:
                continue
            if not tier_allow_soft and su in soft_banned:
                continue
            if (
                not tier_allow_cluster
                and sh.visual_cluster_id
                and sh.visual_cluster_id in used_clusters
            ):
                continue
            return sh
    return None


def _next_motion(motion_seq: list[int], last_motion: list[str | None]) -> str:
    cand = MOTION_CYCLE[motion_seq[0] % len(MOTION_CYCLE)]
    if cand == last_motion[0]:
        motion_seq[0] += 1
        cand = MOTION_CYCLE[motion_seq[0] % len(MOTION_CYCLE)]
    motion_seq[0] += 1
    last_motion[0] = cand
    return cand


def build_media_plan(
    story_plan: StoryPlan,
    project: VirallsProject,
    source_path: Path,
    voice_durations: dict[str, float],
    library_dir: Path,
    *,
    allow_online_assets: bool = True,
    max_duration_sec: float | None = None,
    transport: httpx.BaseTransport | None = None,
) -> MediaPlan:
    """Lập `MediaPlan` bất biến 100% ở 1 chỗ duy nhất (không bao giờ xóa beat)."""
    src = Path(source_path)
    info = probe_media_info(src) if src.is_file() else None
    src_w = info.width if info and info.width > 0 else 720
    src_h = info.height if info and info.height > 0 else 1280
    src_dur = max(
        0.5,
        float(
            (info.duration_s if info and info.duration_s > 0 else 0.0)
            or project.source.duration_sec
            or 10.0
        ),
    )
    src_aspect = src_w / max(1, src_h)

    lock_src = should_lock_source_video_only(
        source_duration_sec=src_dur,
        src_aspect=src_aspect,
        narrative_mode=story_plan.narrative_mode,
        original_duration_sec=project.source.original_duration_sec,
        selected_story_chapter=project.source.selected_story_chapter,
    )

    shots = list(project.source.shots or ())
    hard_banned = set(story_plan.hard_banned_shot_ids)
    soft_banned = set(story_plan.banned_shot_ids) - hard_banned
    spoiler_all = set(story_plan.spoiler_shot_ids)
    used_shot_ids: set[str] = set()
    used_clusters: set[str] = set()
    seen_wiki_hashes: list[int] = []
    used_wiki_urls: set[str] = set()
    used_wiki_series: set[tuple[str, str]] = set()
    credits: list[WikimediaCredit] = list(project.wikimedia_credits or ())
    credit_urls = {c.url for c in credits if c.url}

    wiki_cache_dir = Path(library_dir) / "reference_images" / "viralls"
    story_subject = (
        story_plan.blueprint.central_subject if story_plan.blueprint else story_plan.headline_text
    )
    existing_beats = {b.id: b for b in project.beats}

    motion_seq = [0]
    last_motion: list[str | None] = [None]
    locked_beats: list[MediaBeatSpec] = []
    cursor = 0.0
    repeated_shots: list[str] = []
    repeated_clusters: list[str] = []
    seen_final_shots: set[str] = set()
    seen_final_clusters: set[str] = set()
    consec_same_motion = 0
    prev_global_motion: str | None = None

    for idx, sb in enumerate(story_plan.beats):
        if max_duration_sec is not None and cursor >= float(max_duration_sec):
            break
        v_dur = float(voice_durations.get(sb.beat_id, 0.0) or 0.0)
        if sb.orig_audio_mode == "pause_listen" or sb.evidence_mode == "sfx_evidence":
            target_dur = max(1.6, min(4.2, sb.src_end - sb.src_start))
        else:
            pad = 0.14 if idx < len(story_plan.beats) - 1 else 0.20
            target_dur = max(1.3, v_dur + pad)
        if max_duration_sec is not None:
            rem = float(max_duration_sec) - cursor
            if rem <= 0.25:
                break
            target_dur = min(target_dur, rem)
        target_dur = round(target_dur, 3)

        # Số sub-clip bắt buộc để giữ mỗi cụm cảnh <= 4.5s (kể cả beat cuối!)
        n_parts = (
            max(1, math.ceil(target_dur / 4.2)) if target_dur > MAX_VISUAL_CLUSTER_HOLD_S else 1
        )
        part_durs = [round(target_dur / n_parts, 3) for _ in range(n_parts)]
        part_durs[-1] = round(max(0.4, target_dur - sum(part_durs[:-1])), 3)

        spoiler_for_beat = (
            spoiler_all
            if (
                story_plan.narrative_mode == "plot_twist_misdirect"
                and sb.slot_type in _PRE_TWIST_SLOTS
            )
            else set()
        )
        b_model = existing_beats.get(sb.beat_id)
        pre_wiki_path = (
            b_model.broll_image_path
            if (b_model and b_model.broll_image_path and Path(b_model.broll_image_path).is_file())
            else None
        )
        want_wiki = (not lock_src) and (
            sb.visual_source == "wikimedia_photo" or pre_wiki_path is not None
        )

        subclips: list[MediaSubClip] = []
        beat_credit: WikimediaCredit | None = None
        for p_i, p_dur in enumerate(part_durs):
            motion = _next_motion(motion_seq, last_motion)
            if prev_global_motion == motion:
                consec_same_motion += 1
            prev_global_motion = motion

            if want_wiki and p_i == 0 and pre_wiki_path is not None:
                wiki_key = f"WIKI_{Path(pre_wiki_path).stem}"
                if wiki_key not in used_clusters:
                    used_clusters.add(wiki_key)
                    subclips.append(
                        MediaSubClip(
                            visual_source="wikimedia_photo",
                            shot_id="",
                            src_start=0.0,
                            src_end=p_dur,
                            speed_factor=1.0,
                            image_path=str(pre_wiki_path),
                            timeline_dur=p_dur,
                            motion_style=motion,
                            visual_cluster_id=wiki_key,
                        )
                    )
                    continue

            if want_wiki and allow_online_assets and (p_i == 0 or not shots):
                wiki_res = resolve_wikimedia_for_beat(
                    beat_id=f"{sb.beat_id}_p{p_i + 1}",
                    entity=sb.broll_entity_en,
                    query=sb.broll_query,
                    voice=sb.voice,
                    story_subject=story_subject,
                    cache_dir=wiki_cache_dir,
                    seen_hashes=seen_wiki_hashes,
                    used_urls=used_wiki_urls,
                    used_series=used_wiki_series,
                    transport=transport,
                )
                if wiki_res is not None:
                    dest_p, cred = wiki_res
                    beat_credit = cred
                    if cred.url not in credit_urls:
                        credits.append(cred)
                        credit_urls.add(cred.url)
                    subclips.append(
                        MediaSubClip(
                            visual_source="wikimedia_photo",
                            shot_id="",
                            src_start=0.0,
                            src_end=p_dur,
                            speed_factor=1.0,
                            image_path=str(dest_p),
                            timeline_dur=p_dur,
                            motion_style=motion,
                            visual_cluster_id=f"WIKI_{dest_p.stem}",
                        )
                    )
                    continue

            sh = _pick_unused_shot(
                shots,
                preferred_id=sb.preferred_shot_id if p_i == 0 else None,
                used_shot_ids=used_shot_ids,
                used_clusters=used_clusters,
                hard_banned=hard_banned,
                soft_banned=soft_banned,
                spoiler_banned=spoiler_for_beat,
            )
            if sh is not None:
                used_shot_ids.add(sh.shot_id.upper())
                if sh.visual_cluster_id:
                    used_clusters.add(sh.visual_cluster_id)
                span = max(0.3, sh.end - sh.start)
                take, spd = _fit_shot_speed(span, p_dur)
                subclips.append(
                    MediaSubClip(
                        visual_source="source_video",
                        shot_id=sh.shot_id,
                        src_start=round(sh.start, 3),
                        src_end=round(min(src_dur, sh.start + take), 3),
                        speed_factor=spd,
                        image_path=None,
                        timeline_dur=p_dur,
                        motion_style=motion,
                        visual_cluster_id=sh.visual_cluster_id or sh.shot_id,
                    )
                )
            else:
                # Fallback dùng lát thời gian trên video nguồn (không bao giờ xóa beat!)
                win_s = max(0.0, min(src_dur - 0.5, sb.src_start + p_i * 2.0))
                take, spd = _fit_shot_speed(
                    max(0.5, min(src_dur - win_s, sb.src_end - win_s or p_dur)), p_dur
                )
                subclips.append(
                    MediaSubClip(
                        visual_source="source_video",
                        shot_id=f"SEG_{sb.beat_id}_{p_i}",
                        src_start=round(win_s, 3),
                        src_end=round(min(src_dur, win_s + take), 3),
                        speed_factor=spd,
                        image_path=None,
                        timeline_dur=p_dur,
                        motion_style=motion,
                        visual_cluster_id=f"SEG_{sb.beat_id}_{p_i}",
                    )
                )

        for sc in subclips:
            if sc.shot_id and not sc.shot_id.startswith("SEG_"):
                if sc.shot_id in seen_final_shots and sc.shot_id not in repeated_shots:
                    repeated_shots.append(sc.shot_id)
                seen_final_shots.add(sc.shot_id)
            if sc.visual_cluster_id in seen_final_clusters and sb.beat_id not in repeated_clusters:
                repeated_clusters.append(sb.beat_id)
            seen_final_clusters.add(sc.visual_cluster_id)

        freeze_dur = 0.0
        freeze_at: float | None = None
        eff_fx = sb.impact_fx if len(subclips) == 1 else "none"
        if eff_fx == "freeze_red_callout" and target_dur >= 1.4:
            freeze_dur = min(1.0, round(target_dur * 0.28, 3))
            freeze_at = round(max(0.15, (target_dur - freeze_dur) * sb.impact_offset_ratio), 3)

        t_start = round(cursor, 3)
        t_end = round(cursor + target_dur, 3)
        cursor = t_end
        locked_beats.append(
            MediaBeatSpec(
                beat_id=sb.beat_id,
                beat_index=idx,
                slot_type=sb.slot_type,
                beat_role=sb.beat_role,
                intensity=sb.intensity,
                timeline_start=t_start,
                timeline_end=t_end,
                duration_sec=round(t_end - t_start, 3),
                voice_dur_sec=round(v_dur, 3),
                visual_source=subclips[0].visual_source,
                subclips=tuple(subclips),
                impact_fx=eff_fx,
                impact_offset_ratio=sb.impact_offset_ratio,
                focus_xy=sb.focus_xy,
                freeze_at_local_s=freeze_at,
                freeze_dur_s=freeze_dur,
                callout_text=sb.callout_text or None,
                sfx_query=sb.sfx_query,
                orig_audio_mode=sb.orig_audio_mode,
                evidence_mode=sb.evidence_mode,
                wikimedia_credit=beat_credit,
            )
        )

    tmp_plan = MediaPlan(
        source_path=src,
        source_width=src_w,
        source_height=src_h,
        source_duration_sec=round(src_dur, 3),
        total_duration_sec=round(cursor, 3),
        locked_source_video_only=lock_src,
        beats=tuple(locked_beats),
        wikimedia_credits=tuple(credits),
        max_visual_cluster_hold_s=0.0,
        repeated_shot_ids=tuple(repeated_shots),
        repeated_visual_cluster_beats=tuple(repeated_clusters),
        consecutive_same_motion=consec_same_motion,
        foreign_brand_broll_used=0,
    )
    max_hold = compute_max_visual_cluster_hold_s(tmp_plan)
    return MediaPlan(
        source_path=tmp_plan.source_path,
        source_width=tmp_plan.source_width,
        source_height=tmp_plan.source_height,
        source_duration_sec=tmp_plan.source_duration_sec,
        total_duration_sec=tmp_plan.total_duration_sec,
        locked_source_video_only=tmp_plan.locked_source_video_only,
        beats=tmp_plan.beats,
        wikimedia_credits=tmp_plan.wikimedia_credits,
        max_visual_cluster_hold_s=max_hold,
        repeated_shot_ids=tmp_plan.repeated_shot_ids,
        repeated_visual_cluster_beats=tmp_plan.repeated_visual_cluster_beats,
        consecutive_same_motion=tmp_plan.consecutive_same_motion,
        foreign_brand_broll_used=0,
    )
