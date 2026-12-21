"""Tầng 2 — MediaPlanner bất biến V6.1: khóa dòng chảy 1 chiều xuôi, cụm toàn cục & <= 3.5s."""

from __future__ import annotations

import math
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from hbt.shared.ffmpeg_utils import WINDOWS_LOW_PRIO_FLAGS, ffmpeg_exe, probe_media_info
from hbt.viralls.contracts import (
    MediaBeatSpec,
    MediaPlan,
    MediaSubClip,
    StoryPlan,
)
from hbt.viralls.director.blueprint import (
    DETAIL_VISUAL_FOCUSES,
    compute_forward_slot_windows,
    extract_era_year_info,
    infer_visual_focus,
    should_lock_source_video_only,
)
from hbt.viralls.director.story_director import compute_tile_dhash64, dhash_hamming
from hbt.viralls.media.wikimedia_filter import (
    _has_foreign_brand_cooccurrence,
    extract_subject_tokens,
    normalize_wikimedia_series_key,
    resolve_wikimedia_for_beat,
    subject_matches_candidate,
)
from hbt.viralls.models import ShotInfo, VirallsProject, WikimediaCredit

MAX_VISUAL_CLUSTER_HOLD_S = 3.5
MAX_TALKING_HEAD_CABIN_RATIO = 0.25
SUBCLIP_SPLIT_THRESHOLD_S = 2.90
MIN_SPEED = 0.75
MAX_SPEED = 1.35
DHASH_CLUSTER_THRESHOLD = 14
RGB_HIST_CORR_THRESHOLD = 0.86
STATIC_CLIP_DIFF_THRESHOLD = 7.5
MOTION_CYCLE: tuple[str, ...] = (
    "smooth_push_in",
    "smooth_pan_right",
    "smooth_pull_out",
    "smooth_pan_left",
)
_PRE_TWIST_SLOTS = frozenset({"hook_bait", "setup_misdirect", "tension_clue"})
_PRIMARY_BRANDS = (
    "Ferrari",
    "Lamborghini",
    "Bugatti",
    "Porsche",
    "McLaren",
    "Koenigsegg",
    "Pagani",
    "Maserati",
    "Aston Martin",
    "Toyota",
    "Honda",
    "Hyundai",
    "Kia",
    "Mazda",
    "Ford",
    "VinFast",
    "Nissan",
    "Mercedes",
    "BMW",
)
_MODEL_HINT_RE = re.compile(
    r"(?i)\b(SF90(?:\s+Stradale)?|296\s+GTB|458(?:\s+Italia)?|488(?:\s+GTB)?|"
    r"F8\s+Tributo|F40|F50|Enzo|LaFerrari|250\s+GTO?|Testarossa|Roma|Purosangue|"
    r"Daytona|Pininfarina|Chiron|Veyron|Mistral|Tourbillon|Aventador|Huracan|Revuelto|"
    r"CR-V|HR-V|Camry(?:\s+20\d\d)?|Corolla|Civic|Accord|City|Vios|CX-5|VF\s*8|VF\s*9)\b"
)
_QUERY_NOISE_WORDS = frozenset(
    {
        "cinematic",
        "dark",
        "blur",
        "fast",
        "driving",
        "street",
        "lighting",
        "modern",
        "closeup",
        "close",
        "up",
        "motion",
        "speeding",
        "away",
        "highway",
        "detail",
        "lines",
        "body",
        "curves",
        "normal",
        "sketch",
        "digital",
        "tablet",
        "wireframe",
        "cad",
        "blueprints",
        "showroom",
        "vintage",
        "classic",
    }
)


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


def count_monotonic_timeline_violations(plan: MediaPlan) -> int:
    """Đếm số lần `source_video` tua ngược về đoạn đã chiếu (`src_start < prev_end - 0.05`)."""
    violations = 0
    prev_end: float | None = None
    for beat in plan.beats:
        for sc in beat.subclips:
            if sc.visual_source != "source_video":
                continue
            if prev_end is not None and sc.src_start < prev_end - 0.05:
                violations += 1
            prev_end = sc.src_end if prev_end is None else max(prev_end, sc.src_end)
    return violations


def count_zoom_snapback_events(plan: MediaPlan) -> int:
    """Đếm số cặp sub-clip liên tiếp dùng chung cụm cảnh hoặc chung nguồn ảnh/shot."""
    events = 0
    prev: MediaSubClip | None = None
    for beat in plan.beats:
        for sc in beat.subclips:
            if prev is not None:
                same_cluster = bool(
                    sc.visual_cluster_id and sc.visual_cluster_id == prev.visual_cluster_id
                )
                same_shot = (
                    sc.visual_source == "source_video"
                    and prev.visual_source == "source_video"
                    and bool(sc.shot_id)
                    and sc.shot_id == prev.shot_id
                )
                same_img = (
                    sc.visual_source == "wikimedia_photo"
                    and prev.visual_source == "wikimedia_photo"
                    and bool(sc.image_path)
                    and sc.image_path == prev.image_path
                )
                if same_cluster or same_shot or same_img:
                    events += 1
            prev = sc
    return events


def count_foreign_brand_broll(beats: Sequence[MediaBeatSpec], story_subject: str) -> int:
    """Đếm số beat dùng ảnh B-roll mang tên hãng đối thủ ngoài `story_subject`."""
    target_brands, _ = extract_subject_tokens(story_subject)
    if not target_brands:
        return 0
    foreign = 0
    for beat in beats:
        parts: list[str] = []
        if beat.wikimedia_credit is not None:
            parts.extend([beat.wikimedia_credit.title, beat.wikimedia_credit.artist])
        for sc in beat.subclips:
            if sc.visual_source == "wikimedia_photo" and sc.image_path:
                parts.append(Path(sc.image_path).stem.replace("_", " ").replace("-", " "))
        hay = " ".join(p for p in parts if p).strip()
        if hay and _has_foreign_brand_cooccurrence(hay, target_brands=target_brands):
            foreign += 1
    return foreign


def _rgb_hist8_norm(arr: np.ndarray) -> np.ndarray:
    hist = np.concatenate(
        [np.histogram(arr[:, :, c], bins=8, range=(0, 256))[0] for c in range(3)]
    ).astype(np.float64)
    hist = hist - hist.mean()
    norm = float(np.linalg.norm(hist))
    return hist / norm if norm > 1e-9 else hist


def _analyze_source_shots(
    source_path: Path,
    shots: Sequence[ShotInfo],
    src_dur: float,
) -> tuple[dict[str, str], dict[str, bool]]:
    """Phân cụm toàn cục (`dHash <= 14` & `hist >= 0.50` hoặc `>= 0.86`) & đo `is_static_clip`."""
    if not shots:
        return {}, {}
    ordered = sorted(shots, key=lambda s: (s.start, s.end))
    clusters_out: dict[str, str] = {
        s.shot_id.upper(): (s.visual_cluster_id or f"G{i + 1:02d}") for i, s in enumerate(ordered)
    }
    static_out: dict[str, bool] = {s.shot_id.upper(): ((s.end - s.start) < 1.2) for s in ordered}
    if not source_path.is_file():
        return clusters_out, static_out

    sample_fps = min(4.0, max(1.0, 480.0 / max(1.0, src_dur)))
    w, h = 96, 96
    frame_bytes = w * h * 3
    cmd = [
        ffmpeg_exe(),
        "-hide_banner",
        "-v",
        "error",
        "-threads",
        "1",
        "-i",
        str(source_path),
        "-vf",
        f"fps={sample_fps:.3f},scale={w}:{h}:flags=bilinear",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    try:
        pr = subprocess.run(
            cmd,
            capture_output=True,
            timeout=25.0,
            creationflags=WINDOWS_LOW_PRIO_FLAGS,
            check=False,
        )
    except Exception:
        return clusters_out, static_out

    n_frames = len(pr.stdout) // frame_bytes
    if pr.returncode != 0 or n_frames <= 0:
        return clusters_out, static_out
    frames = np.frombuffer(pr.stdout[: n_frames * frame_bytes], dtype=np.uint8).reshape(
        (n_frames, h, w, 3)
    )

    def _frame_at(t: float) -> np.ndarray:
        idx = min(n_frames - 1, max(0, int(round(max(0.0, t) * sample_fps))))
        return frames[idx]

    triples: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    for sh in ordered:
        span = max(0.05, sh.end - sh.start)
        t0 = min(sh.end - 0.02, sh.start + 0.15 * span)
        tm = min(sh.end, max(sh.start, sh.mid))
        t1 = max(sh.start + 0.02, sh.start + 0.85 * span)
        triples.append((_frame_at(t0), _frame_at(tm), _frame_at(t1)))

    # Khử viền/banner tĩnh (nếu có trên clip 9:16) trước khi tính dHash & histogram
    mid_stack = np.stack([t[1] for t in triples], axis=0).astype(np.float32)
    row_std = np.mean(np.std(mid_stack, axis=0), axis=(1, 2))
    active_rows = np.where(row_std > 6.0)[0]
    y0, y1 = (int(active_rows[0]), int(active_rows[-1]) + 1) if len(active_rows) >= 24 else (0, h)

    dhashes: list[int] = []
    hists: list[np.ndarray] = []
    for sh, (a0, am, a1) in zip(ordered, triples, strict=True):
        r0 = a0[y0:y1].astype(np.float32)
        rm_u8 = am[y0:y1]
        rm = rm_u8.astype(np.float32)
        r1 = a1[y0:y1].astype(np.float32)
        mdiff = max(float(np.mean(np.abs(rm - r0))), float(np.mean(np.abs(r1 - rm))))
        static_out[sh.shot_id.upper()] = (mdiff < STATIC_CLIP_DIFF_THRESHOLD) or (
            (sh.end - sh.start) < 1.2
        )
        im_roi = Image.fromarray(rm_u8, mode="RGB")
        try:
            dhashes.append(compute_tile_dhash64(im_roi))
        finally:
            im_roi.close()
        hists.append(_rgb_hist8_norm(rm_u8))

    # Union-Find gộp mọi shot giống nhau về dHash hoặc tương quan histogram RGB
    n_s = len(ordered)
    parent = list(range(n_s))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n_s):
        for j in range(i + 1, n_s):
            hd = dhash_hamming(dhashes[i], dhashes[j])
            hc = float(np.dot(hists[i], hists[j]))
            if (hd <= DHASH_CLUSTER_THRESHOLD and hc >= 0.50) or hc >= RGB_HIST_CORR_THRESHOLD:
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    if ri < rj:
                        parent[rj] = ri
                    else:
                        parent[ri] = rj

    root_to_cid: dict[int, str] = {}
    for i, sh in enumerate(ordered):
        root = _find(i)
        if root not in root_to_cid:
            root_to_cid[root] = f"G{len(root_to_cid) + 1:02d}"
        clusters_out[sh.shot_id.upper()] = root_to_cid[root]
    return clusters_out, static_out


def _fit_shot_speed(shot_span: float, target_dur: float) -> tuple[float, float]:
    if target_dur <= 0.05:
        return min(shot_span, 0.5), 1.0
    raw_spd = shot_span / target_dur
    if raw_spd < MIN_SPEED:
        return shot_span, MIN_SPEED
    if raw_spd > MAX_SPEED:
        return min(shot_span, target_dur * MAX_SPEED), MAX_SPEED
    return shot_span, round(raw_spd, 4)


def _next_motion(motion_seq: list[int], last_motion: list[str | None]) -> str:
    cand = MOTION_CYCLE[motion_seq[0] % len(MOTION_CYCLE)]
    if cand == last_motion[0]:
        motion_seq[0] += 1
        cand = MOTION_CYCLE[motion_seq[0] % len(MOTION_CYCLE)]
    motion_seq[0] += 1
    last_motion[0] = cand
    return cand


def _pick_forward_shot(
    shots: Sequence[ShotInfo],
    *,
    src_cursor: float,
    src_dur: float = 0.0,
    preferred_id: str | None,
    remaining_subs_needed: int,
    allow_online_assets: bool,
    used_shot_ids: set[str],
    used_clusters: set[str],
    prev_cluster_id: str | None,
    hard_banned: set[str],
    soft_banned: set[str],
    spoiler_banned: set[str],
    reserved_shots: set[str] = frozenset(),
    reserved_clusters: set[str] = frozenset(),
    max_start_before: float | None = None,
    talking_head_ids: set[str] = frozenset(),
    talking_head_dur: float = 0.0,
    max_talking_head_dur: float = 1e9,
    prev_was_talking_head: bool = False,
    subclip_dur: float = 0.0,
    allow_soft: bool = False,
    desired_visual_focus: str = "general",
) -> ShotInfo | None:
    """Chọn shot 1 chiều xuôi (`start >= src_cursor - 0.05`), khóa cụm & ưu tiên cận chi tiết."""
    candidates: list[ShotInfo] = []
    for sh in shots:
        su = sh.shot_id.upper()
        cid = sh.visual_cluster_id or su
        if sh.start < src_cursor - 0.05:
            continue
        if max_start_before is not None and sh.start >= max_start_before - 0.15:
            continue
        if su in used_shot_ids or su in hard_banned or su in spoiler_banned or su in reserved_shots:
            continue
        if not allow_soft and su in soft_banned:
            continue
        if su in talking_head_ids and (
            prev_was_talking_head or (talking_head_dur + subclip_dur > max_talking_head_dur + 1e-6)
        ):
            continue
        if cid in used_clusters or cid == prev_cluster_id or cid in reserved_clusters:
            continue
        candidates.append(sh)

    if not candidates:
        return None

    want_detail = desired_visual_focus in DETAIL_VISUAL_FOCUSES
    max_jump = max(12.0, src_dur * 0.28) if (src_dur > 0.0 and remaining_subs_needed >= 2) else 1e9
    min_needed = max(0, remaining_subs_needed)

    def _find_detail_candidate(jump_limit: float) -> ShotInfo | None:
        if not want_detail or allow_soft:
            return None
        for idx, sh in enumerate(candidates):
            if sh.visual_focus != desired_visual_focus:
                continue
            if (sh.start - src_cursor) > jump_limit:
                break
            rem_clusters = len(
                {(c.visual_cluster_id or c.shot_id.upper()) for c in candidates[idx + 1 :]}
            )
            if rem_clusters >= min_needed:
                return sh
        return None

    if preferred_id and not allow_soft:
        pref_u = preferred_id.upper()
        for idx, sh in enumerate(candidates):
            if sh.shot_id.upper() != pref_u:
                continue
            if (sh.start - src_cursor) > max_jump:
                break
            rem_clusters = len(
                {(c.visual_cluster_id or c.shot_id.upper()) for c in candidates[idx + 1 :]}
            )
            if rem_clusters >= min_needed:
                if want_detail and sh.visual_focus != desired_visual_focus:
                    detail_sh = _find_detail_candidate(max_jump)
                    if detail_sh is not None:
                        return detail_sh
                return sh
            break

    if want_detail:
        detail_jump = (
            max(20.0, src_dur * 0.40) if (src_dur > 0.0 and remaining_subs_needed >= 2) else 1e9
        )
        detail_sh = _find_detail_candidate(detail_jump)
        if detail_sh is not None:
            return detail_sh

    return candidates[0]


def _build_wiki_query_candidates(
    *,
    entity: str,
    query: str,
    voice: str,
    story_subject: str,
    part_index: int = 0,
    era_year_hint: int | None = None,
) -> list[tuple[str, str]]:
    """Tạo danh sách `(entity, query)` Wikimedia ưu tiên model nêu trong lời thoại."""
    hay = f"{voice} {entity} {query} {story_subject}"
    primary_brand = next((b for b in _PRIMARY_BRANDS if b.lower() in hay.lower()), "")
    models = list(
        dict.fromkeys(m.strip() for m in _MODEL_HINT_RE.findall(voice or "") if m.strip())
    )
    if not models:
        models = list(
            dict.fromkeys(
                m.strip() for m in _MODEL_HINT_RE.findall(f"{entity} {query}") if m.strip()
            )
        )

    model_cands: list[tuple[str, str]] = []
    for mdl in models:
        q_m = (
            mdl
            if (not primary_brand or primary_brand.lower() in mdl.lower())
            else f"{primary_brand} {mdl}"
        )
        model_cands.append((q_m, q_m))
    if len(model_cands) > 1 and part_index > 0:
        shift = part_index % len(model_cands)
        model_cands = model_cands[shift:] + model_cands[:shift]

    cands: list[tuple[str, str]] = list(model_cands)
    if (
        era_year_hint is not None
        and story_subject.strip()
        and str(era_year_hint) not in story_subject
    ):
        cands.insert(0, (story_subject.strip(), f"{story_subject.strip()} {era_year_hint}"))
    raw_q = (query or entity or story_subject).strip()
    raw_e = (entity or primary_brand or raw_q).strip()
    if raw_q:
        cands.append((raw_e, raw_q))

    cleaned_toks = [
        t
        for t in re.split(r"[\s,]+", f"{entity} {query}")
        if t.isascii() and t.isalnum() and t.lower() not in _QUERY_NOISE_WORDS
    ]
    if primary_brand and primary_brand.lower() not in [t.lower() for t in cleaned_toks]:
        cleaned_toks.insert(0, primary_brand)
    clean_q = " ".join(dict.fromkeys(cleaned_toks[:4])).strip()
    if clean_q:
        cands.append((primary_brand or clean_q, clean_q))

    if story_subject.strip():
        cands.append((story_subject.strip(), story_subject.strip()))
    if primary_brand and not story_subject.strip():
        cands.extend(
            [
                (primary_brand, f"{primary_brand} supercar"),
                (primary_brand, primary_brand),
            ]
        )

    seen_q: set[str] = set()
    uniq: list[tuple[str, str]] = []
    for ent, qq in cands:
        key = qq.lower().strip()
        if key and key not in seen_q:
            seen_q.add(key)
            uniq.append((ent, qq))
    return uniq


def _resolve_wiki_fallback(
    *,
    beat_id: str,
    entity: str,
    query: str,
    voice: str,
    story_subject: str,
    wiki_cache_dir: Path,
    seen_wiki_hashes: list[int],
    used_wiki_urls: set[str],
    used_wiki_series: set[tuple[str, str]],
    transport: httpx.BaseTransport | None,
    part_index: int = 0,
    era_year_hint: int | None = None,
    explicit_model_year: bool | None = None,
) -> tuple[Path, WikimediaCredit] | None:
    for cand_ent, cand_q in _build_wiki_query_candidates(
        entity=entity,
        query=query,
        voice=voice,
        story_subject=story_subject,
        part_index=part_index,
        era_year_hint=era_year_hint,
    ):
        res = resolve_wikimedia_for_beat(
            beat_id=beat_id,
            entity=cand_ent,
            query=cand_q,
            voice=voice,
            story_subject=story_subject,
            cache_dir=wiki_cache_dir,
            seen_hashes=seen_wiki_hashes,
            used_urls=used_wiki_urls,
            used_series=used_wiki_series,
            transport=transport,
            era_year_hint=era_year_hint,
            explicit_model_year=explicit_model_year,
        )
        if res is not None:
            return res
    return None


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
    """Lập `MediaPlan` bất biến xuôi chiều 1 chiều, khóa cụm toàn cục & <= 3.5s/cảnh."""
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

    raw_shots = sorted(project.source.shots or (), key=lambda s: (s.start, s.end))
    cluster_map, static_map = _analyze_source_shots(src, raw_shots, src_dur)
    shots = [
        sh.model_copy(
            update={
                "visual_cluster_id": cluster_map.get(sh.shot_id.upper(), sh.visual_cluster_id),
                "visual_focus": (
                    sh.visual_focus
                    if sh.visual_focus != "general"
                    else infer_visual_focus(
                        sh.source_transcript,
                        is_talking_head_cabin=sh.is_talking_head_cabin,
                    )
                ),
            }
        )
        for sh in raw_shots
    ]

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
    # Nạp sẵn URL / series / dHash Wikimedia đã gắn ở Director để fallback không chọn trùng
    for cred in credits:
        if cred.url:
            used_wiki_urls.add(cred.url)
        stem, norm_a, _ = normalize_wikimedia_series_key(cred.title, cred.artist)
        if stem:
            used_wiki_series.add((stem, norm_a))
    for bm in project.beats:
        if bm.broll_url:
            used_wiki_urls.add(bm.broll_url)
        if bm.broll_image_path and Path(bm.broll_image_path).is_file():
            try:
                with Image.open(bm.broll_image_path) as im:
                    seen_wiki_hashes.append(compute_tile_dhash64(im))
            except Exception:
                pass
        if bm.broll_credit:
            title_part = bm.broll_credit.rsplit("(", 1)[0].strip()
            stem, norm_a, _ = normalize_wikimedia_series_key(title_part, "")
            if stem:
                used_wiki_series.add((stem, norm_a))
    story_subject = (
        story_plan.central_subject
        or (story_plan.blueprint.central_subject if story_plan.blueprint else "")
        or story_plan.headline_text
    ).strip()
    inf_era, inf_explicit = extract_era_year_info(
        story_subject,
        project.source.original_title,
        project.source.story_angle,
        project.source.topic_prompt,
    )
    era_hint = story_plan.era_year_hint if story_plan.era_year_hint is not None else inf_era
    explicit_era = bool(story_plan.explicit_model_year or inf_explicit)
    existing_beats = {b.id: b for b in project.beats}

    talking_head_ids: set[str] = {
        *(s.upper() for s in story_plan.talking_head_cabin_shot_ids),
        *(s.upper() for s in project.source.talking_head_cabin_shot_ids),
        *(s.shot_id.upper() for s in shots if s.is_talking_head_cabin),
    }
    if not talking_head_ids and not lock_src and len(shots) >= 6:
        host_cluster_counts: dict[str, int] = {}
        for sh in shots:
            if sh.audio_tag == "host_speech" and sh.visual_cluster_id:
                host_cluster_counts[sh.visual_cluster_id] = (
                    host_cluster_counts.get(sh.visual_cluster_id, 0) + 1
                )
        for sh in shots:
            if (
                sh.audio_tag == "host_speech"
                and sh.visual_cluster_id
                and host_cluster_counts.get(sh.visual_cluster_id, 0) >= 2
            ):
                talking_head_ids.add(sh.shot_id.upper())

    # Tính trước thời lượng & số sub-clip (<= 2.90s/subclip) cho toàn bộ beat
    beat_specs: list[tuple[int, object, float, list[float]]] = []
    pre_cursor = 0.0
    for idx, sb in enumerate(story_plan.beats):
        if max_duration_sec is not None and pre_cursor >= float(max_duration_sec):
            break
        v_dur = float(voice_durations.get(sb.beat_id, 0.0) or 0.0)
        if sb.orig_audio_mode == "pause_listen" or sb.evidence_mode == "sfx_evidence":
            target_dur = max(1.8, min(3.8, sb.src_end - sb.src_start))
        else:
            pad = 0.14 if idx < len(story_plan.beats) - 1 else 0.20
            target_dur = max(1.3, v_dur + pad)
        if max_duration_sec is not None:
            rem = float(max_duration_sec) - pre_cursor
            if rem <= 0.25:
                break
            target_dur = min(target_dur, rem)
        target_dur = round(target_dur, 3)

        n_parts = (
            max(2, math.ceil(target_dur / 2.85)) if target_dur > SUBCLIP_SPLIT_THRESHOLD_S else 1
        )
        part_durs = [round(target_dur / n_parts, 3) for _ in range(n_parts)]
        part_durs[-1] = round(max(0.4, target_dur - sum(part_durs[:-1])), 3)
        beat_specs.append((idx, sb, target_dur, part_durs))
        pre_cursor = round(pre_cursor + target_dur, 3)

    slot_windows: list[tuple[float, float]] = []
    if lock_src and beat_specs:
        slot_windows = compute_forward_slot_windows(
            [sb.slot_type for _, sb, _, _ in beat_specs],  # type: ignore[misc]
            src_dur,
            narrative_mode=story_plan.narrative_mode,
            weights=[td for _, _, td, _ in beat_specs],
        )
        # Cắt bỏ đoạn đuôi bị cấm (vd sticker outro S13 ở cuối clip ngắn) nếu phần sạch đủ dài
        clean_end = max(
            (sh.end for sh in shots if sh.shot_id.upper() not in (hard_banned | soft_banned)),
            default=src_dur,
        )
        if 0.72 * src_dur <= clean_end < src_dur:
            slot_windows = [
                (min(lo, clean_end - 0.15), min(hi, clean_end)) for lo, hi in slot_windows
            ]

    total_subclips = sum(len(pd) for _, _, _, pd in beat_specs)
    total_planned_dur = max(0.5, sum(td for _, _, td, _ in beat_specs))
    max_talking_head_dur = total_planned_dur * MAX_TALKING_HEAD_CABIN_RATIO
    talking_head_dur = 0.0
    prev_was_talking_head = False
    matched_wiki_count = 0
    total_wiki_count = 0
    subclip_counter = 0
    src_cursor = 0.0
    prev_cluster_id: str | None = None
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

    pause_reservations: list[tuple[int, float, set[str], set[str]]] = []
    for p_pos, (p_idx, _sb_obj, _td, _pd) in enumerate(beat_specs):
        p_sb = story_plan.beats[p_idx]
        if p_sb.orig_audio_mode != "pause_listen":
            continue
        ov = [s for s in shots if s.end > p_sb.src_start + 0.05 and s.start < p_sb.src_end - 0.05]
        pause_reservations.append(
            (
                p_pos,
                float(p_sb.src_start),
                {s.shot_id.upper() for s in ov},
                {(s.visual_cluster_id or s.shot_id.upper()) for s in ov},
            )
        )

    for b_pos, (idx, sb_obj, target_dur, part_durs) in enumerate(beat_specs):
        sb = story_plan.beats[idx]
        _ = sb_obj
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
        want_wiki = (
            (not lock_src)
            and sb.orig_audio_mode != "pause_listen"
            and (sb.visual_source == "wikimedia_photo" or pre_wiki_path is not None)
        )

        subclips: list[MediaSubClip] = []
        beat_credit: WikimediaCredit | None = None
        beat_win_lo, beat_win_hi = slot_windows[b_pos] if lock_src else (0.0, src_dur)
        beat_tot_dur = max(0.1, sum(part_durs))

        if sb.orig_audio_mode == "pause_listen":
            motion = _next_motion(motion_seq, last_motion)
            if prev_global_motion == motion:
                consec_same_motion += 1
            prev_global_motion = motion
            subclip_counter += 1
            q_st = max(src_cursor, min(max(0.0, src_dur - 1.8), float(sb.src_start)))
            q_span = max(1.8, min(3.8, float(sb.src_end - sb.src_start) or target_dur))
            q_en = round(min(src_dur, q_st + q_span), 3)
            actual_dur = round(max(0.5, q_en - q_st), 3)
            src_cursor = max(src_cursor, q_en)
            matched_sh = next(
                (s for s in shots if s.end > q_st + 0.05 and s.start < q_en - 0.05),
                None,
            )
            su = matched_sh.shot_id.upper() if matched_sh else f"QUOTE_{sb.beat_id}"
            cid = (
                (matched_sh.visual_cluster_id or su)
                if matched_sh
                else f"PAUSE_{subclip_counter:02d}"
            )
            is_th = su in talking_head_ids
            if is_th:
                talking_head_dur += actual_dur
            if matched_sh:
                used_shot_ids.add(su)
            used_clusters.add(cid)
            prev_was_talking_head = is_th
            prev_cluster_id = cid
            subclips.append(
                MediaSubClip(
                    visual_source="source_video",
                    shot_id=su,
                    src_start=round(q_st, 3),
                    src_end=q_en,
                    speed_factor=1.0,
                    image_path=None,
                    timeline_dur=actual_dur,
                    motion_style=motion,
                    visual_cluster_id=cid,
                    is_static_clip=static_map.get(su, False),
                    is_talking_head_cabin=is_th,
                )
            )
            t_start = round(cursor, 3)
            t_end = round(cursor + actual_dur, 3)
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
                    duration_sec=actual_dur,
                    voice_dur_sec=actual_dur,
                    visual_source="source_video",
                    subclips=tuple(subclips),
                    impact_fx="none",
                    impact_offset_ratio=sb.impact_offset_ratio,
                    focus_xy=sb.focus_xy,
                    callout_text=None,
                    sfx_query=sb.sfx_query,
                    orig_audio_mode="pause_listen",
                    evidence_mode=sb.evidence_mode,
                    wikimedia_credit=None,
                )
            )
            continue

        upcoming_pauses = [p for p in pause_reservations if p[0] > b_pos]
        res_sids: set[str] = set()
        res_cids: set[str] = set()
        next_pause_st: float | None = None
        for _pp, p_st, p_sids, p_cids in upcoming_pauses:
            res_sids.update(p_sids)
            res_cids.update(p_cids)
            if next_pause_st is None or p_st < next_pause_st:
                next_pause_st = p_st

        for p_i, p_dur in enumerate(part_durs):
            motion = _next_motion(motion_seq, last_motion)
            if prev_global_motion == motion:
                consec_same_motion += 1
            prev_global_motion = motion
            subclip_counter += 1
            remaining_subs = max(0, total_subclips - subclip_counter)

            if lock_src:
                # Luồng 1 chiều xuôi khớp 5 ô cho clip dọc / twist ngắn (0% tua ngược)
                sub_frac_end = sum(part_durs[: p_i + 1]) / beat_tot_dur
                win_start = max(src_cursor, beat_win_lo)
                win_target_end = beat_win_lo + (beat_win_hi - beat_win_lo) * sub_frac_end
                # Bỏ qua shot cấm/spoiler hoặc phần đuôi < 0.25s của shot trước tại đầu beat
                for sh in shots:
                    su = sh.shot_id.upper()
                    if sh.start <= win_start < sh.end and sh.end < beat_win_hi - 0.35:
                        if (
                            su in hard_banned
                            or su in spoiler_for_beat
                            or (p_i == 0 and (sh.end - win_start) < 0.25)
                        ):
                            win_start = max(win_start, sh.end)
                avail_span = max(0.25, max(win_target_end, win_start + 0.25) - win_start)
                take, spd = _fit_shot_speed(min(avail_span, p_dur * MAX_SPEED), p_dur)
                w_end = round(min(src_dur, win_start + take), 3)
                src_cursor = max(src_cursor, w_end)

                ov_shots = [
                    sh for sh in shots if sh.end > win_start + 0.02 and sh.start < w_end - 0.02
                ]
                is_static = (
                    all(static_map.get(sh.shot_id.upper(), False) for sh in ov_shots)
                    if ov_shots
                    else ((w_end - win_start) < p_dur * 0.65)
                )
                base_sid = ov_shots[0].shot_id if ov_shots else f"SEG_{sb.beat_id}"
                sid = f"{base_sid}_P{subclip_counter}"
                cid = f"FWD_{subclip_counter:02d}"
                prev_cluster_id = cid
                subclips.append(
                    MediaSubClip(
                        visual_source="source_video",
                        shot_id=sid,
                        src_start=round(win_start, 3),
                        src_end=w_end,
                        speed_factor=spd,
                        image_path=None,
                        timeline_dur=p_dur,
                        motion_style=motion,
                        visual_cluster_id=cid,
                        is_static_clip=is_static,
                    )
                )
                continue

            if (
                want_wiki
                and p_i == 0
                and pre_wiki_path is None
                and sb.visual_focus in DETAIL_VISUAL_FOCUSES
            ):
                detail_sh = _pick_forward_shot(
                    shots,
                    src_cursor=src_cursor,
                    src_dur=src_dur,
                    preferred_id=sb.preferred_shot_id,
                    remaining_subs_needed=remaining_subs,
                    allow_online_assets=allow_online_assets,
                    used_shot_ids=used_shot_ids,
                    used_clusters=used_clusters,
                    prev_cluster_id=prev_cluster_id,
                    hard_banned=hard_banned,
                    soft_banned=soft_banned,
                    spoiler_banned=spoiler_for_beat,
                    reserved_shots=res_sids,
                    reserved_clusters=res_cids,
                    max_start_before=next_pause_st,
                    talking_head_ids=talking_head_ids,
                    talking_head_dur=talking_head_dur,
                    max_talking_head_dur=max_talking_head_dur,
                    prev_was_talking_head=prev_was_talking_head,
                    subclip_dur=p_dur,
                    allow_soft=False,
                    desired_visual_focus=sb.visual_focus,
                )
                if detail_sh is not None and detail_sh.visual_focus == sb.visual_focus:
                    su = detail_sh.shot_id.upper()
                    cid = detail_sh.visual_cluster_id or su
                    used_shot_ids.add(su)
                    used_clusters.add(cid)
                    prev_cluster_id = cid
                    is_th = su in talking_head_ids
                    if is_th:
                        talking_head_dur += p_dur
                    prev_was_talking_head = is_th
                    eff_s = max(src_cursor, detail_sh.start)
                    span = max(0.3, detail_sh.end - eff_s)
                    take, spd = _fit_shot_speed(span, p_dur)
                    eff_e = round(min(src_dur, eff_s + take), 3)
                    src_cursor = max(src_cursor, detail_sh.end)
                    subclips.append(
                        MediaSubClip(
                            visual_source="source_video",
                            shot_id=detail_sh.shot_id,
                            src_start=round(eff_s, 3),
                            src_end=eff_e,
                            speed_factor=spd,
                            image_path=None,
                            timeline_dur=p_dur,
                            motion_style=motion,
                            visual_cluster_id=cid,
                            is_static_clip=static_map.get(su, span < 1.2),
                            is_talking_head_cabin=is_th,
                        )
                    )
                    continue

            if want_wiki and p_i == 0 and pre_wiki_path is not None:
                wiki_key = f"WIKI_{Path(pre_wiki_path).stem}"
                if wiki_key not in used_clusters and wiki_key != prev_cluster_id:
                    used_clusters.add(wiki_key)
                    prev_cluster_id = wiki_key
                    prev_was_talking_head = False
                    wiki_hay = " ".join(
                        p
                        for p in (
                            b_model.broll_credit if b_model else "",
                            Path(pre_wiki_path).stem.replace("_", " ").replace("-", " "),
                        )
                        if p
                    )
                    is_subj_match = subject_matches_candidate(story_subject, wiki_hay)
                    total_wiki_count += 1
                    if is_subj_match:
                        matched_wiki_count += 1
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
                            is_static_clip=True,
                            subject_matched_wikimedia=is_subj_match,
                        )
                    )
                    continue

            if want_wiki and allow_online_assets and (p_i == 0 or not shots):
                wiki_res = _resolve_wiki_fallback(
                    beat_id=f"{sb.beat_id}_p{p_i + 1}",
                    entity=sb.broll_entity_en,
                    query=sb.broll_query,
                    voice=sb.voice,
                    story_subject=story_subject,
                    wiki_cache_dir=wiki_cache_dir,
                    seen_wiki_hashes=seen_wiki_hashes,
                    used_wiki_urls=used_wiki_urls,
                    used_wiki_series=used_wiki_series,
                    transport=transport,
                    part_index=p_i,
                    era_year_hint=era_hint,
                    explicit_model_year=explicit_era,
                )
                if wiki_res is not None:
                    dest_p, cred = wiki_res
                    beat_credit = cred
                    if cred.url not in credit_urls:
                        credits.append(cred)
                        credit_urls.add(cred.url)
                    cid = f"WIKI_{dest_p.stem}"
                    used_clusters.add(cid)
                    prev_cluster_id = cid
                    prev_was_talking_head = False
                    is_subj_match = subject_matches_candidate(
                        story_subject, f"{cred.title} {cred.artist}"
                    )
                    total_wiki_count += 1
                    if is_subj_match:
                        matched_wiki_count += 1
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
                            visual_cluster_id=cid,
                            is_static_clip=True,
                            subject_matched_wikimedia=is_subj_match,
                        )
                    )
                    continue

            sh = _pick_forward_shot(
                shots,
                src_cursor=src_cursor,
                src_dur=src_dur,
                preferred_id=sb.preferred_shot_id if p_i == 0 else None,
                remaining_subs_needed=remaining_subs,
                allow_online_assets=allow_online_assets,
                used_shot_ids=used_shot_ids,
                used_clusters=used_clusters,
                prev_cluster_id=prev_cluster_id,
                hard_banned=hard_banned,
                soft_banned=soft_banned,
                spoiler_banned=spoiler_for_beat,
                reserved_shots=res_sids,
                reserved_clusters=res_cids,
                max_start_before=next_pause_st,
                talking_head_ids=talking_head_ids,
                talking_head_dur=talking_head_dur,
                max_talking_head_dur=max_talking_head_dur,
                prev_was_talking_head=prev_was_talking_head,
                subclip_dur=p_dur,
                allow_soft=False,
                desired_visual_focus=sb.visual_focus,
            )
            # Nếu lời beat nêu đích danh model xe (vd SF90 Stradale / 296 GTB) mà shot xuôi
            # chỉ là fallback không khớp preferred_shot_id -> lấy ảnh Wikimedia đúng model
            want_exact_model_wiki = (
                allow_online_assets
                and bool(_MODEL_HINT_RE.search(sb.voice or ""))
                and (
                    sh is None
                    or (
                        sb.preferred_shot_id is not None
                        and sh.shot_id.upper() != sb.preferred_shot_id.upper()
                    )
                )
            )
            if want_exact_model_wiki:
                wiki_res = _resolve_wiki_fallback(
                    beat_id=f"{sb.beat_id}_p{p_i + 1}_mdl",
                    entity=sb.broll_entity_en,
                    query=sb.broll_query or sb.visual_intent,
                    voice=sb.voice,
                    story_subject=story_subject,
                    wiki_cache_dir=wiki_cache_dir,
                    seen_wiki_hashes=seen_wiki_hashes,
                    used_wiki_urls=used_wiki_urls,
                    used_wiki_series=used_wiki_series,
                    transport=transport,
                    part_index=p_i,
                    era_year_hint=era_hint,
                    explicit_model_year=explicit_era,
                )
                if wiki_res is not None:
                    dest_p, cred = wiki_res
                    beat_credit = cred
                    if cred.url not in credit_urls:
                        credits.append(cred)
                        credit_urls.add(cred.url)
                    cid = f"WIKI_{dest_p.stem}"
                    used_clusters.add(cid)
                    prev_cluster_id = cid
                    prev_was_talking_head = False
                    is_subj_match = subject_matches_candidate(
                        story_subject, f"{cred.title} {cred.artist}"
                    )
                    total_wiki_count += 1
                    if is_subj_match:
                        matched_wiki_count += 1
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
                            visual_cluster_id=cid,
                            is_static_clip=True,
                            subject_matched_wikimedia=is_subj_match,
                        )
                    )
                    continue

            if sh is not None:
                su = sh.shot_id.upper()
                cid = sh.visual_cluster_id or su
                used_shot_ids.add(su)
                used_clusters.add(cid)
                prev_cluster_id = cid
                is_th = su in talking_head_ids
                if is_th:
                    talking_head_dur += p_dur
                prev_was_talking_head = is_th
                eff_s = max(src_cursor, sh.start)
                span = max(0.3, sh.end - eff_s)
                take, spd = _fit_shot_speed(span, p_dur)
                eff_e = round(min(src_dur, eff_s + take), 3)
                src_cursor = max(src_cursor, sh.end)
                subclips.append(
                    MediaSubClip(
                        visual_source="source_video",
                        shot_id=sh.shot_id,
                        src_start=round(eff_s, 3),
                        src_end=eff_e,
                        speed_factor=spd,
                        image_path=None,
                        timeline_dur=p_dur,
                        motion_style=motion,
                        visual_cluster_id=cid,
                        is_static_clip=static_map.get(su, span < 1.2),
                        is_talking_head_cabin=is_th,
                    )
                )
                continue

            # Hết shot sạch khớp chủ thể -> tự bù bằng Wikimedia dương tính theo model trong voice
            if allow_online_assets:
                wiki_res = _resolve_wiki_fallback(
                    beat_id=f"{sb.beat_id}_p{p_i + 1}_fb",
                    entity=sb.broll_entity_en,
                    query=sb.broll_query or sb.visual_intent,
                    voice=sb.voice,
                    story_subject=story_subject,
                    wiki_cache_dir=wiki_cache_dir,
                    seen_wiki_hashes=seen_wiki_hashes,
                    used_wiki_urls=used_wiki_urls,
                    used_wiki_series=used_wiki_series,
                    transport=transport,
                    part_index=p_i,
                    era_year_hint=era_hint,
                    explicit_model_year=explicit_era,
                )
                if wiki_res is not None:
                    dest_p, cred = wiki_res
                    beat_credit = cred
                    if cred.url not in credit_urls:
                        credits.append(cred)
                        credit_urls.add(cred.url)
                    cid = f"WIKI_{dest_p.stem}"
                    used_clusters.add(cid)
                    prev_cluster_id = cid
                    prev_was_talking_head = False
                    is_subj_match = subject_matches_candidate(
                        story_subject, f"{cred.title} {cred.artist}"
                    )
                    total_wiki_count += 1
                    if is_subj_match:
                        matched_wiki_count += 1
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
                            visual_cluster_id=cid,
                            is_static_clip=True,
                            subject_matched_wikimedia=is_subj_match,
                        )
                    )
                    continue

            # Dự phòng offline cuối cùng (TUYỆT ĐỐI không xả banned_shot_ids / hãng lạ):
            prev_was_talking_head = False
            win_s = min(max(0.0, src_cursor), max(0.0, src_dur - 0.04))
            tail_avail = max(0.1, src_dur - win_s)
            take, spd = _fit_shot_speed(min(tail_avail, p_dur * MAX_SPEED), p_dur)
            win_e = round(min(src_dur, win_s + take), 3)
            src_cursor = max(src_cursor, win_e)
            cid = f"SEG_{sb.beat_id}_{p_i}"
            prev_cluster_id = cid
            subclips.append(
                MediaSubClip(
                    visual_source="source_video",
                    shot_id=cid,
                    src_start=round(win_s, 3),
                    src_end=win_e,
                    speed_factor=spd,
                    image_path=None,
                    timeline_dur=p_dur,
                    motion_style=motion,
                    visual_cluster_id=cid,
                    is_static_clip=(tail_avail < 0.5),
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
            freeze_dur = min(0.75, round(target_dur * 0.25, 3))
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
                stat_callout=(
                    sb.stat_callout
                    if (
                        sb.stat_callout
                        and sb.orig_audio_mode != "pause_listen"
                        and sb.slot_type in ("tension_clue", "twist_reveal")
                    )
                    else None
                ),
            )
        )

    foreign_broll = count_foreign_brand_broll(locked_beats, story_subject)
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
        foreign_brand_broll_used=foreign_broll,
    )
    max_hold = compute_max_visual_cluster_hold_s(tmp_plan)
    mono_viol = count_monotonic_timeline_violations(tmp_plan)
    snap_ev = count_zoom_snapback_events(tmp_plan)
    th_ratio = round(talking_head_dur / max(0.1, cursor), 4)
    wiki_ratio = round(matched_wiki_count / total_wiki_count, 4) if total_wiki_count > 0 else 1.0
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
        foreign_brand_broll_used=foreign_broll,
        monotonic_timeline_violations=mono_viol,
        zoom_snapback_events=snap_ev,
        talking_head_cabin_ratio=th_ratio,
        subject_matched_wikimedia_ratio=wiki_ratio,
    )
